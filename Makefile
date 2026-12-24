# Copyright 2024-2026 .chance (dotchance)
# SPDX-License-Identifier: AGPL-3.0-only
# Additional terms under AGPL-3.0 Section 7 are in the NOTICE file.
# NodalArc Build System
# Run `make help` for available targets.
#
# The Makefile is a facade over lifecycle scripts. Keep Make responsible for
# the public command surface and simple dependency wiring; put stateful cluster
# orchestration in scripts/ where it can be tested directly.

-include config.mk

# ---------------------------------------------------------------------------
# Defaults (overridable via config.mk or environment)
# ---------------------------------------------------------------------------

KUBECONFIG      ?= /etc/rancher/k3s/k3s.yaml
SUDO_CTR        ?= sudo
MODE            ?= auto
REGISTRY_HOST   ?= $(shell bash scripts/detect-registry.sh 2>/dev/null)
DEFAULT_SESSION ?= catalog/nodalarc/sessions/earth-leo-simple.yaml
NAMESPACE       ?= nodalarc

export KUBECONFIG

# The image prefix is derived from REGISTRY_HOST by scripts/na-mode.sh; it is
# not configurable. A prefix from config.mk or the environment is refused
# here, and the script refuses one for direct invocation.
ifneq ($(strip $(REGISTRY_PREFIX)),)
$(error REGISTRY_PREFIX is not a setting; the lifecycle scripts derive the prefix from REGISTRY_HOST)
endif

# The Helm release name is fixed to nodalarc (scripts/na-lib.sh). A
# HELM_RELEASE from config.mk or the environment is refused here, and the
# library refuses one for direct script invocation.
ifneq ($(strip $(HELM_RELEASE)),)
$(error HELM_RELEASE is not a setting; the release name is fixed to nodalarc)
endif

# Image tag: content identity, not just HEAD identity.
# Clean tree -> <sha>; dirty tree -> <sha>-<diffhash> (scripts/na-tag.sh).
# Two different trees can never share a tag, so the registry can never serve
# stale code under a current name and concurrent builds cannot race.
GIT_SHA := $(shell git rev-parse --short HEAD)
ifeq ($(strip $(GIT_SHA)),)
$(error Unable to resolve git SHA; run from a git checkout)
endif
TAG     ?= $(shell bash scripts/na-tag.sh)
PROJECT_VERSION ?= $(shell bash scripts/na-project-version.sh)
ifeq ($(strip $(PROJECT_VERSION)),)
PROJECT_VERSION := 0+unknown
endif
BUILD_DATE ?= $(shell date -u +%Y-%m-%dT%H:%M:%SZ 2>/dev/null || echo unknown)
# nodalarc-legal is the repository root as a named build context. Images copy
# only LICENSE, NOTICE, THIRD_PARTY_NOTICES.md and LICENSES/ from it (the root
# .dockerignore admits them), whatever their own build context is.
DOCKER_BUILD_METADATA_ARGS = --build-arg VCS_REF=$(GIT_SHA) --build-arg BUILD_DATE=$(BUILD_DATE) --build-context nodalarc-legal=.
RUNTIME_CONSTRAINTS ?= build/runtime-constraints.txt

# ---------------------------------------------------------------------------
# Image names
# ---------------------------------------------------------------------------

IMAGE_REF = $$(MODE='$(MODE)' REGISTRY_HOST='$(REGISTRY_HOST)' TAG='$(TAG)' NA_IMAGES_NO_CLUSTER=1 bash scripts/na-images.sh image-for $(1))
IMAGE_REF_TAG = $$(MODE='$(MODE)' REGISTRY_HOST='$(REGISTRY_HOST)' TAG='$(TAG)' NA_IMAGES_NO_CLUSTER=1 bash scripts/na-images.sh image-for-tag $(1) $(2))
# Each image carries its own component's version: its VERSION file plus the tag.
COMPONENT_VERSION = $$(TAG='$(TAG)' bash scripts/na-images.sh component-version $(1))

# ---------------------------------------------------------------------------
# Phony targets
# ---------------------------------------------------------------------------

.PHONY: help all deps build load install reinstall upgrade session lint lint-policy typecheck format-diff generate-contracts check-contracts dead-code \
        test test-integration test-runtime-matrix test-builder-e2e \
        ensure-frontend-deps \
        teardown force-teardown reset-platform restart clean clean-deps clean-images \
        clean-registry purge-containerd nuke status check-registry test-backend test-frontend \
        build-frontends build-images ensure-base-images build-base-images \
        _runtime-constraints _clear-build-cache build-base build-frr build-probe build-fwd \
        build-ome build-scheduler build-node-agent build-vs-api \
        build-operator build-vf build-measurement \
        check-deps \
        deploy-all deploy-ome deploy-scheduler deploy-node-agent deploy-measurement \
        deploy-vs-api deploy-operator deploy-vf

.DEFAULT_GOAL := help

# ---------------------------------------------------------------------------
# Help and lifecycle map
# ---------------------------------------------------------------------------

help: ## Show this help
	@echo "NodalArc Build System"
	@echo "Copyright 2024-2026 .chance (dotchance)"
	@echo "Official source: https://github.com/dotchance/nodalarc"
	@echo ""
	@echo "Quick start from a clean checkout/K3s state:"
	@echo "  sudo scripts/bootstrap-dev-machine.sh"
	@echo "  make all"
	@echo ""
	@echo "Validated square-one lifecycle:"
	@echo "  make nuke && make all"
	@echo ""
	@echo "Targets:"
	@grep -E '^[a-zA-Z0-9_-]+:.*?## ' Makefile | sort | \
		awk 'BEGIN {FS = ":.*?## "}; {printf "  \033[36m%-22s\033[0m %s\n", $$1, $$2}'
	@echo ""
	@echo "State transitions:"
	@echo "  Clean bring-up:       make all"
	@echo "  From scratch proof:   make nuke && make all"
	@echo "  Existing platform:    make build && make load && make upgrade"
	@echo "  Destructive refresh:  make build && make load && make reinstall && make session"
	@echo "  Session switch:       make session DEFAULT_SESSION=catalog/nodalarc/sessions/earth-leo-walker.yaml"
	@echo "  Emergency only:       make force-teardown"
	@echo ""
	@echo "Notes:"
	@echo "  install refuses existing platform state; use upgrade or reinstall instead."
	@echo "  nuke removes NodalArc state, images, build artifacts, and dependencies; K3s remains."
	@echo "  force-teardown skips deterministic host cleanup and may leave kernel/container state behind."
	@echo ""
	@echo "Settings:  copy config.mk.example to config.mk"
	@echo "  MODE            = $(MODE)"
	@echo "  REGISTRY_HOST   = $(REGISTRY_HOST)"
	@echo "  KUBECONFIG      = $(KUBECONFIG)"
	@echo "  DEFAULT_SESSION = $(DEFAULT_SESSION)"
	@echo "  TAG             = $(TAG)"

# ---------------------------------------------------------------------------
# Primary lifecycle entry point
# ---------------------------------------------------------------------------
#
# This is the normal clean-state path after bootstrap-dev-machine has prepared the
# machine. It intentionally includes load before install so Helm never starts
# pods whose images have not been placed where K3s can pull them.

all: deps build ## Clean-state pipeline: deps → build → load → install → session → status
	$(MAKE) load install session
	@echo ""
	@echo "=== NodalArc is running ==="
	@$(MAKE) status
	@echo ""
	@echo "[all] Next: use 'make status' to inspect, 'make session DEFAULT_SESSION=...' to switch sessions, or 'make build && make load && make upgrade' after source changes."
	@echo ""

# ---------------------------------------------------------------------------
# Dependencies
# ---------------------------------------------------------------------------
#
# deps is idempotent setup for the build machine. It installs the Python
# dependencies the lifecycle scripts use, but it does not build images or touch
# K3s. The page compiles inside the VF image's own build stage, so building and
# installing NodalArc needs no Node.js here; the frontend targets for page work
# (test, test-frontend, build-frontends) install the frontend dependencies.

deps: check-deps ## Install Python dependencies (idempotent)
	@echo "[deps] Installing Python dependencies..."
	uv sync
	@echo "[deps] Done."

check-deps:
	@command -v uv >/dev/null 2>&1    || { echo "ERROR: uv not found. Run: curl -LsSf https://astral.sh/uv/install.sh | sh"; exit 1; }
	@command -v docker >/dev/null 2>&1 || { echo "ERROR: docker not found. Run: sudo scripts/bootstrap-dev-machine.sh"; exit 1; }
	@command -v kubectl >/dev/null 2>&1 || { echo "ERROR: kubectl not found. Run: sudo scripts/bootstrap-dev-machine.sh"; exit 1; }
	@command -v helm >/dev/null 2>&1   || { echo "ERROR: helm not found. Run: sudo scripts/bootstrap-dev-machine.sh"; exit 1; }

# ---------------------------------------------------------------------------
# Registry diagnostics
# ---------------------------------------------------------------------------
#
# Multi-node clusters need an image registry that every node can pull from.
# This target explains what Make resolved and fails early if the registry is
# unreachable from the developer host.

check-registry: ## Report resolved REGISTRY_HOST and verify the registry is reachable
	@if [ -z "$(REGISTRY_HOST)" ]; then \
		echo "[check-registry] REGISTRY_HOST is empty — single-node mode."; \
		echo "[check-registry]   'make load' will import images directly into K3s containerd."; \
		echo "[check-registry]   Set REGISTRY_HOST (or populate /etc/rancher/k3s/registries.yaml"; \
		echo "[check-registry]   with a mirror entry) to enable multi-node mode."; \
	else \
		echo "[check-registry] REGISTRY_HOST = $(REGISTRY_HOST)"; \
		printf "[check-registry] Probing http://%s/v2/_catalog ... " "$(REGISTRY_HOST)"; \
		if curl -sf --max-time 5 "http://$(REGISTRY_HOST)/v2/_catalog" >/dev/null 2>&1; then \
			echo "OK"; \
		else \
			echo "FAIL"; \
			echo "[check-registry] ERROR: registry at $(REGISTRY_HOST) is not reachable from this host."; \
			echo "[check-registry]   - Is the registry running?  (docker ps | grep registry)"; \
			echo "[check-registry]   - Is the hostname resolvable here?  (getent hosts $(REGISTRY_HOST))"; \
			echo "[check-registry]   - Does /etc/rancher/k3s/registries.yaml on every cluster node"; \
			echo "[check-registry]     declare this host as a mirror?  (that is the cluster operator's"; \
			echo "[check-registry]     job; we don't check remote nodes from here)"; \
			exit 1; \
		fi; \
	fi

# ---------------------------------------------------------------------------
# Build artifacts
# ---------------------------------------------------------------------------
#
# Build targets produce local artifacts only: frontend dist/ directories and
# Docker images tagged with the current git SHA. They do not install anything
# into Kubernetes.

build: deps build-images ## Build all Docker images
	@echo "[build] All images built with tag $(TAG)."
	@echo "[build] Next: make load"

build-frontends: ensure-frontend-deps ## Build VF frontend
	@echo "[build] Building VF frontend..."
	cd frontend && VITE_BUILD_HASH='$(GIT_SHA)' npm run build

build-images: _clear-build-cache build-base-images build-ome build-scheduler build-node-agent \
              build-vs-api build-operator build-vf

_runtime-constraints:
	@mkdir -p "$$(dirname '$(RUNTIME_CONSTRAINTS)')"
	uv export --frozen --only-group runtime --no-emit-project --no-hashes --format requirements.txt > '$(RUNTIME_CONSTRAINTS)'

_clear-build-cache:
	@docker builder prune --filter type=source.local -f >/dev/null 2>&1 || true

ensure-base-images:
	@for logical in base frr probe $(STACK_IMAGES); do \
		img=$$(MODE='$(MODE)' REGISTRY_HOST='$(REGISTRY_HOST)' TAG='$(TAG)' NA_IMAGES_NO_CLUSTER=1 bash scripts/na-images.sh image-for-tag $$logical latest); \
		if ! docker image inspect $$img >/dev/null 2>&1; then \
			echo "[build] Base image $$img not found — building base images..."; \
			$(MAKE) build-base-images; \
			break; \
		fi; \
	done

# The session images that deliver an upstream program (HDTN, ION, picoquic, the
# uD3TN tools). Each builds from images/NAME with that directory as its context.
STACK_IMAGES := hdtn ion picoquic ud3tn-tools

build-base-images: build-base build-frr build-probe ## Build session images (base, FRR, probe, the stacks)
	@for name in $(STACK_IMAGES); do \
		ref=$$(MODE='$(MODE)' REGISTRY_HOST='$(REGISTRY_HOST)' TAG='$(TAG)' NA_IMAGES_NO_CLUSTER=1 bash scripts/na-images.sh image-for $$name) || exit 1; \
		latest=$$(MODE='$(MODE)' REGISTRY_HOST='$(REGISTRY_HOST)' TAG='$(TAG)' NA_IMAGES_NO_CLUSTER=1 bash scripts/na-images.sh image-for-tag $$name latest) || exit 1; \
		echo "docker build images/$$name/ -> $$ref"; \
		version=$$(TAG='$(TAG)' bash scripts/na-images.sh component-version $$name) || exit 1; \
		docker build $(DOCKER_BUILD_METADATA_ARGS) --build-arg PROJECT_VERSION="$$version" -t "$$ref" -t "$$latest" images/$$name/ || exit 1; \
		bash scripts/na-image-sbom.sh $$name "$$ref" "$$latest" || exit 1; \
	done

build-base:
	docker build $(DOCKER_BUILD_METADATA_ARGS) --build-arg PROJECT_VERSION="$(call COMPONENT_VERSION,base)" -t "$(call IMAGE_REF,base)" -t "$(call IMAGE_REF_TAG,base,latest)" images/base/
	@bash scripts/na-image-sbom.sh base "$(call IMAGE_REF,base)" "$(call IMAGE_REF_TAG,base,latest)"

build-frr: ## Build FRR image (official FRR base + our entrypoint)
	docker build $(DOCKER_BUILD_METADATA_ARGS) --build-arg PROJECT_VERSION="$(call COMPONENT_VERSION,frr)" -t "$(call IMAGE_REF,frr)" -t "$(call IMAGE_REF_TAG,frr,latest)" -t "$(call IMAGE_REF_TAG,frr,10)" images/frr/
	@bash scripts/na-image-sbom.sh frr "$(call IMAGE_REF,frr)" "$(call IMAGE_REF_TAG,frr,latest)" "$(call IMAGE_REF_TAG,frr,10)"

build-probe: _runtime-constraints
	docker build $(DOCKER_BUILD_METADATA_ARGS) --build-arg PROJECT_VERSION="$(call COMPONENT_VERSION,probe)" -t "$(call IMAGE_REF,probe)" -t "$(call IMAGE_REF_TAG,probe,latest)" -f images/probe/Dockerfile .
	@bash scripts/na-image-sbom.sh probe "$(call IMAGE_REF,probe)" "$(call IMAGE_REF_TAG,probe,latest)"

build-ome: _runtime-constraints ## Build OME image
	docker build $(DOCKER_BUILD_METADATA_ARGS) --build-arg PROJECT_VERSION="$(call COMPONENT_VERSION,ome)" -f services/ome/Dockerfile -t "$(call IMAGE_REF,ome)" -t "$(call IMAGE_REF_TAG,ome,latest)" .
	@bash scripts/na-image-sbom.sh ome "$(call IMAGE_REF,ome)" "$(call IMAGE_REF_TAG,ome,latest)"

build-scheduler: _runtime-constraints ## Build Scheduler image
	docker build $(DOCKER_BUILD_METADATA_ARGS) --build-arg PROJECT_VERSION="$(call COMPONENT_VERSION,scheduler)" -f services/scheduler/Dockerfile -t "$(call IMAGE_REF,scheduler)" -t "$(call IMAGE_REF_TAG,scheduler,latest)" .
	@bash scripts/na-image-sbom.sh scheduler "$(call IMAGE_REF,scheduler)" "$(call IMAGE_REF_TAG,scheduler,latest)"

build-node-agent: _runtime-constraints ## Build Node Agent image
	docker build $(DOCKER_BUILD_METADATA_ARGS) --build-arg PROJECT_VERSION="$(call COMPONENT_VERSION,node-agent)" -f services/node_agent/Dockerfile -t "$(call IMAGE_REF,node-agent)" -t "$(call IMAGE_REF_TAG,node-agent,latest)" .
	@bash scripts/na-image-sbom.sh node-agent "$(call IMAGE_REF,node-agent)" "$(call IMAGE_REF_TAG,node-agent,latest)"

build-vs-api: _runtime-constraints ## Build VS-API image
	docker build $(DOCKER_BUILD_METADATA_ARGS) --build-arg PROJECT_VERSION="$(call COMPONENT_VERSION,vs-api)" -f services/vs_api/Dockerfile -t "$(call IMAGE_REF,vs-api)" -t "$(call IMAGE_REF_TAG,vs-api,latest)" .
	@bash scripts/na-image-sbom.sh vs-api "$(call IMAGE_REF,vs-api)" "$(call IMAGE_REF_TAG,vs-api,latest)"

build-operator: _runtime-constraints ## Build Operator image
	docker build $(DOCKER_BUILD_METADATA_ARGS) --build-arg PROJECT_VERSION="$(call COMPONENT_VERSION,operator)" -f services/nodalarc_operator/Dockerfile -t "$(call IMAGE_REF,operator)" -t "$(call IMAGE_REF_TAG,operator,latest)" .
	@bash scripts/na-image-sbom.sh operator "$(call IMAGE_REF,operator)" "$(call IMAGE_REF_TAG,operator,latest)"

build-measurement: _runtime-constraints ## Build MI (Measurement) image
	docker build $(DOCKER_BUILD_METADATA_ARGS) --build-arg PROJECT_VERSION="$(call COMPONENT_VERSION,measurement)" -f services/measurement/Dockerfile -t "$(call IMAGE_REF,measurement)" -t "$(call IMAGE_REF_TAG,measurement,latest)" .
	@bash scripts/na-image-sbom.sh measurement "$(call IMAGE_REF,measurement)" "$(call IMAGE_REF_TAG,measurement,latest)"

build-vf: ## Build VF (visualization) image (compiles the frontend in its build stage)
	docker build $(DOCKER_BUILD_METADATA_ARGS) --build-arg PROJECT_VERSION="$(call COMPONENT_VERSION,vf)" --build-arg BUILD_HASH=$(GIT_SHA) -t "$(call IMAGE_REF,vf)" -t "$(call IMAGE_REF_TAG,vf,latest)" frontend/
	@bash scripts/na-image-sbom.sh vf "$(call IMAGE_REF,vf)" "$(call IMAGE_REF_TAG,vf,latest)"

# ---------------------------------------------------------------------------
# Image transport
# ---------------------------------------------------------------------------
#
# load is the bridge between local Docker builds and the cluster runtime:
# single-node imports into K3s containerd; multi-node pushes to REGISTRY_HOST.

load: ## Import images into K3s (single-node) or push to registry (multi-node)
	@MODE='$(MODE)' REGISTRY_HOST='$(REGISTRY_HOST)' TAG='$(TAG)' SUDO_CTR='$(SUDO_CTR)' KUBECONFIG='$(KUBECONFIG)' NAMESPACE='$(NAMESPACE)' bash scripts/na-load-images.sh

# ---------------------------------------------------------------------------
# Platform lifecycle
# ---------------------------------------------------------------------------
#
# Platform targets own the Helm release and long-running platform pods. They
# do not create or switch emulation sessions; session is a separate lifecycle
# transition below.

# install waits for EVERY platform Deployment to reach Available AND the
# Node Agent DaemonSet to finish rolling out. Any failure (timeout, a
# placement value that admits no server, readiness probe failing) surfaces as exit-nonzero,
# never a silent "Platform ready". The desired=0 check catches a
# placement.nodeSelector or placement.tolerations value that admits the
# DaemonSet on no server, so it silently schedules zero pods.
install: ## Helm install the platform chart; refuses existing platform state
	@ACTION=install MODE='$(MODE)' REGISTRY_HOST='$(REGISTRY_HOST)' TAG='$(TAG)' PROJECT_VERSION='$(PROJECT_VERSION)' SUDO_CTR='$(SUDO_CTR)' KUBECONFIG='$(KUBECONFIG)' NAMESPACE='$(NAMESPACE)' bash scripts/na-install-platform.sh

reinstall: ## Explicit destructive reinstall through official teardown
	@ACTION=reinstall MODE='$(MODE)' REGISTRY_HOST='$(REGISTRY_HOST)' TAG='$(TAG)' PROJECT_VERSION='$(PROJECT_VERSION)' SUDO_CTR='$(SUDO_CTR)' KUBECONFIG='$(KUBECONFIG)' NAMESPACE='$(NAMESPACE)' bash scripts/na-install-platform.sh

# ---------------------------------------------------------------------------
# Session lifecycle and platform restarts
# ---------------------------------------------------------------------------
#
# session creates or switches the active emulation workload after the platform
# is healthy. restart is a blunt operational tool for already-installed
# platform pods; it does not change Helm values or session state.

session: ## Start a session (DEFAULT_SESSION=...); refuses a drifted platform
	@MODE='$(MODE)' KUBECONFIG='$(KUBECONFIG)' NAMESPACE='$(NAMESPACE)' REGISTRY_HOST='$(REGISTRY_HOST)' TAG='$(TAG)' bash scripts/na-drift.sh --check || { \
		echo ""; \
		echo "[session] REFUSED: the platform is not running this tree's images."; \
		echo "[session] Next: make deploy-<service> for a drifted service; make deploy-all for drifted session images or everything."; \
		exit 1; \
	}
	@KUBECONFIG='$(KUBECONFIG)' NAMESPACE='$(NAMESPACE)' DEFAULT_SESSION='$(DEFAULT_SESSION)' bash scripts/na-session.sh

restart: ## Bounce all platform pods on their CURRENT images (no code deploy; use deploy-* to ship code)
	@# This population is deliberate: the six platform workloads and never NATS,
	@# whose restart would drop every client connection for no code change. It
	@# differs from the inventory's platform resources by that one exclusion.
	@echo "[restart] Rolling restart of all platform deployments and daemonsets..."
	@for dep in ome nodalarc-scheduler nodalarc-vs-api nodalarc-operator nodalarc-vf; do \
		kubectl get deployment/$$dep -n $(NAMESPACE) >/dev/null; \
		kubectl rollout restart deployment/$$dep -n $(NAMESPACE); \
		echo "  Restarted deployment/$$dep"; \
	done
	@kubectl get daemonset/nodalarc-node-agent -n $(NAMESPACE) >/dev/null
	@kubectl rollout restart daemonset/nodalarc-node-agent -n $(NAMESPACE)
	@echo "  Restarted daemonset/nodalarc-node-agent"
	@echo "[restart] Waiting for rollout..."
	@for dep in ome nodalarc-scheduler nodalarc-vs-api nodalarc-operator nodalarc-vf; do \
		kubectl rollout status deployment/$$dep -n $(NAMESPACE) --timeout=60s; \
	done
	@kubectl rollout status daemonset/nodalarc-node-agent -n $(NAMESPACE) --timeout=60s
	@echo "[restart] Done."

# ---------------------------------------------------------------------------
# upgrade — in-place Helm upgrade without teardown
# ---------------------------------------------------------------------------
#
# Updates image tags and Helm values via `helm upgrade` without
# tearing down the namespace. Use after committing to update the Helm
# release with the new git SHA tags. Session pods are not affected.
#
# Workflow:
#   git commit → make build && make load && make upgrade

upgrade: ## In-place Helm upgrade (updates image tags, no teardown)
	@ACTION=upgrade MODE='$(MODE)' REGISTRY_HOST='$(REGISTRY_HOST)' TAG='$(TAG)' PROJECT_VERSION='$(PROJECT_VERSION)' SUDO_CTR='$(SUDO_CTR)' KUBECONFIG='$(KUBECONFIG)' NAMESPACE='$(NAMESPACE)' bash scripts/na-install-platform.sh

# ---------------------------------------------------------------------------
# Iterative service deploys
# ---------------------------------------------------------------------------
#
# deploy-* is the fast inner loop against an already installed platform:
#   edit code -> make deploy-vs-api -> test -> repeat
#
# How it works (scripts/na-deploy-service.sh):
#   1. Build the one image (layer cache makes unchanged layers instant).
#   2. Push the content-addressed tag (na-tag.sh: dirty trees get their own
#      tag, so this push can never overwrite a different tree's image).
#   3. helm upgrade --reuse-values --set images.<svc>=<ref> — Helm OWNS the
#      image reference, so the deploy MOVES it; Kubernetes rolls exactly
#      this one workload. (A bare `rollout restart` re-pulls whatever tag
#      the spec already pins — after any commit that silently redeployed
#      the OLD image. Deploys move references; restart only bounces pods.)
#   4. Wait for convergence with a budget that scales for the node-agent
#      DaemonSet (it re-verifies wiring per session pod before serving);
#      "still progressing" extends the wait, only a stalled rollout fails.
#   5. PROVE it: the running pods' image digest must equal the pushed
#      digest, or the deploy fails loudly with both values.
#
# Works identically before and after commits. `make upgrade` remains the
# all-services path that also refreshes buildTag and chart values.

define _deploy-service
	@MODE='$(MODE)' REGISTRY_HOST='$(REGISTRY_HOST)' TAG='$(TAG)' SUDO_CTR='$(SUDO_CTR)' KUBECONFIG='$(KUBECONFIG)' NAMESPACE='$(NAMESPACE)' bash scripts/na-deploy-service.sh $1
endef

deploy-all: build-base-images build-ome build-scheduler build-node-agent build-vs-api build-operator build-vf ## Build + push + Helm-move + verify every platform service and the session images
	$(call _deploy-service,ome)
	$(call _deploy-service,scheduler)
	$(call _deploy-service,node-agent)
	$(call _deploy-service,vs-api)
	$(call _deploy-service,operator)
	$(call _deploy-service,vf)
	@MODE='$(MODE)' REGISTRY_HOST='$(REGISTRY_HOST)' TAG='$(TAG)' SUDO_CTR='$(SUDO_CTR)' KUBECONFIG='$(KUBECONFIG)' NAMESPACE='$(NAMESPACE)' bash scripts/na-deploy-session-images.sh

deploy-ome: build-ome ## Build + push + Helm-move + digest-verify OME
	$(call _deploy-service,ome)

deploy-scheduler: build-scheduler ## Build + push + Helm-move + digest-verify Scheduler
	$(call _deploy-service,scheduler)

deploy-node-agent: build-node-agent ## Build + push + Helm-move + digest-verify Node Agent
	$(call _deploy-service,node-agent)

deploy-vs-api: build-vs-api ## Build + push + Helm-move + digest-verify VS-API
	$(call _deploy-service,vs-api)

deploy-operator: build-operator ## Build + push + Helm-move + digest-verify Operator
	$(call _deploy-service,operator)

deploy-vf: build-vf ## Build + push + Helm-move + digest-verify VF
	$(call _deploy-service,vf)

deploy-measurement: build-measurement ## Build the MI image; deployment is unavailable while MI is deferred (the inventory maps no workload)
	$(call _deploy-service,measurement)

# ---------------------------------------------------------------------------
# Status
# ---------------------------------------------------------------------------

status: ## Show cluster status (pods, phase, links) + image drift table
	@MODE='$(MODE)' KUBECONFIG='$(KUBECONFIG)' NAMESPACE='$(NAMESPACE)' REGISTRY_HOST='$(REGISTRY_HOST)' DEFAULT_SESSION='$(DEFAULT_SESSION)' TAG='$(TAG)' bash scripts/na-status.sh
	@MODE='$(MODE)' KUBECONFIG='$(KUBECONFIG)' NAMESPACE='$(NAMESPACE)' REGISTRY_HOST='$(REGISTRY_HOST)' TAG='$(TAG)' bash scripts/na-drift.sh || true

# ---------------------------------------------------------------------------
# Lint and static analysis
# ---------------------------------------------------------------------------

lint: lint-policy typecheck ## Run lint, type, formatting, and high-confidence dead-code checks
	uv run ruff check .
	uv run ruff format --check .
	$(MAKE) dead-code

lint-policy: ## Verify lint policy was not weakened
	uv run python scripts/check-lint-policy.py

typecheck: ## Type-check Builder, session-configuration, and OME frame authority boundaries
	uv run mypy --explicit-package-bases \
		lib/nodalarc/catalog_closure.py \
		lib/nodalarc/catalog_refs.py \
		lib/nodalarc/catalog_registry.py \
		lib/nodalarc/catalog_repository.py \
		lib/nodalarc/catalog_upload.py \
		lib/nodalarc/document_errors.py \
		lib/nodalarc/explain.py \
		lib/nodalarc/link_metadata.py \
		lib/nodalarc/link_rule_candidates.py \
		lib/nodalarc/filesystem_catalog_repository.py \
		lib/nodalarc/prepared_session.py \
		lib/nodalarc/prepared_tree.py \
		lib/nodalarc/runtime_config.py \
		lib/nodalarc/runtime_service_config.py \
		lib/nodalarc/models/builder_api.py \
		lib/nodalarc/models/builder_catalog_api.py \
		lib/nodalarc/models/builder_controls_api.py \
		lib/nodalarc/models/builder_visual_api.py \
		lib/nodalarc/models/decision_explanation.py \
		lib/nodalarc/models/ground_policy.py \
		lib/nodalarc/models/link_decisions.py \
		lib/nodalarc/models/link_rules.py \
		lib/nodalarc/models/resolved_session.py \
		lib/nodalarc/models/scheduler_ops.py \
		lib/nodalarc/models/session_sources.py \
		services/vs_api/builder_catalog_draft.py \
		services/vs_api/builder_catalog_service.py \
		services/vs_api/builder_compiler.py \
		services/vs_api/builder_control_mutation.py \
		services/vs_api/builder_control_tree.py \
		services/vs_api/builder_session_service.py \
		services/vs_api/builder_visual_draft.py \
		services/vs_api/builder_yaml.py \
		services/vs_api/catalog_context.py \
		services/vs_api/session_deployment.py \
		services/vs_api/transition_operations.py \
		lib/nodalarc/frames.py \
		lib/nodalarc/physics/__init__.py \
		lib/nodalarc/physics/__main__.py \
		lib/nodalarc/physics/context.py \
		lib/nodalarc/physics/coverage.py \
		lib/nodalarc/physics/datasets.py \
		lib/nodalarc/physics/ephemeris_table.py \
		lib/nodalarc/physics/errors.py \
		lib/nodalarc/physics/geodesy.py \
		lib/nodalarc/physics/kepler.py \
		lib/nodalarc/physics/lighttime.py \
		lib/nodalarc/physics/motion.py \
		lib/nodalarc/physics/occlusion.py \
		lib/nodalarc/physics/samples.py \
		lib/nodalarc/physics/satellites.py \
		lib/nodalarc/physics/session.py \
		lib/nodalarc/geo.py \
		lib/nodalarc/ome_runtime.py \
		lib/nodalarc/propagator.py \
		services/ome/direction_checks.py \
		services/ome/event_stream.py \
		services/ome/ground_visibility_engine.py \
		services/ome/isl_engine.py \
		services/ome/long_delay_signals.py \
		services/ome/propagation_engine.py \
		services/ome/snapshot_builder.py \
		services/ome/visibility.py

format-diff: ## Preview deterministic Ruff import and formatting changes
	uv run ruff check --select I --fix --diff .
	uv run ruff format --diff .

generate-contracts: ## Regenerate the page's contract types from the backend models
	uv run python scripts/gen_builder_api_types.py

check-contracts: ## Verify the page's generated contract types are current
	uv run python scripts/gen_builder_api_types.py --check

dead-code: ## Report high-confidence unused code findings
	uv run vulture lib services tools scripts images adapters --min-confidence 80

# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------
#
# Unit tests should not require a live cluster. Integration tests are explicit
# because they assume a running platform or cluster-adjacent services.

ensure-frontend-deps: frontend/node_modules/.bin/vitest

frontend/node_modules/.bin/vitest: frontend/package.json frontend/package-lock.json
	@echo "[deps] Installing VF frontend dependencies..."
	cd frontend && npm ci
	@echo "[deps] Checking for high-severity vulnerabilities..."
	@node scripts/check-npm-audit.mjs frontend

test: ensure-frontend-deps ## Run all unit tests (no sudo needed)
	@backend=0; frontend=0; \
	uv run pytest --ignore=tests/integration --tb=short -q || backend=$$?; \
	cd frontend && npm test || frontend=$$?; \
	if [ $$backend -ne 0 ] || [ $$frontend -ne 0 ]; then \
		echo ""; echo "[test] FAILURES: backend=$$backend frontend=$$frontend"; exit 1; \
	fi

test-backend: ## Run Python unit tests
	uv run pytest --ignore=tests/integration --tb=short -q

test-frontend: ensure-frontend-deps ## Run frontend unit tests (vitest)
	cd frontend && npm test

test-integration: ## Run integration tests (requires running cluster)
	uv run pytest tests/integration --tb=short -q

test-runtime-matrix: ## Destructively qualify every shipped session against the live runtime
	@echo "[runtime-matrix] WARNING: this replaces the active NodalArc session in $(NAMESPACE) once per shipped session."
	@NAMESPACE='$(NAMESPACE)' PYTHONPATH=lib uv run pytest tests/integration/operator -m catalog --tb=short -q -rA

test-builder-e2e: ## Destructively qualify authored sessions (Builder, YAML, forked objects) on the live cluster
	@echo "[builder-e2e] WARNING: this replaces the active NodalArc session in $(NAMESPACE)."
	@NAMESPACE='$(NAMESPACE)' PYTHONPATH=lib uv run pytest tests/integration/operator/test_authoring.py --tb=short -q -rA

perf-test: ## Run OME performance budgets; artifacts land in perf-results/
	@echo "[perf-test] Running the OME performance scenario matrix against checked-in budgets."
	@echo "[perf-test] Each scenario drives the production compute_step path and writes a"
	@echo "[perf-test] provenance-stamped artifact (git sha, host fingerprint, per-segment p50/p95)."
	@NODALARC_PERF=1 uv run pytest tests/perf --tb=short -q -s || { \
		echo ""; \
		echo "[perf-test] BUDGET FAILURE: a scenario exceeded its per-step p50 ceiling."; \
		echo "[perf-test] Next: read the failing scenario's artifact in perf-results/ —"; \
		echo "[perf-test]       the per-segment breakdown attributes the regression."; \
		exit 1; \
	}
	@echo ""
	@echo "[perf-test] No regressions against the checked-in ceilings. Product-target verdicts"
	@echo "[perf-test] (1x realtime / 60x compression at the 1 Hz tick) are in the table above —"
	@echo "[perf-test] a scenario can be regression-clean and still fail a product target."
	@echo "[perf-test] Artifacts + trend index: perf-results/"

# ---------------------------------------------------------------------------
# Reset and teardown
# ---------------------------------------------------------------------------
#
# teardown is the normal deterministic cleanup path. force-teardown is a
# break-glass Kubernetes removal when the lifecycle tooling itself is broken;
# it intentionally warns because it can leave host/container state behind.

teardown: ## Full teardown — pods, namespace, cluster resources, kernel state
	@KUBECONFIG='$(KUBECONFIG)' NAMESPACE='$(NAMESPACE)' bash scripts/na-teardown.sh

force-teardown: ## Break-glass Kubernetes removal only; does not verify host cleanup
	@echo "[force-teardown] BREAK-GLASS: deterministic cleanup will not be performed."
	@# The release name literal below is the one copy outside scripts/na-lib.sh:
	@# a /bin/sh recipe cannot source the library. The name is fixed to nodalarc.
	@helm uninstall nodalarc -n $(NAMESPACE) --ignore-not-found --timeout=120s 2>/dev/null || true
	@kubectl delete namespace $(NAMESPACE) --timeout=30s 2>/dev/null || true
	@echo "[force-teardown] Next: make nuke to verify square-one cleanup before redeploying."

reset-platform: ## Teardown platform and runtime caches but keep dependencies
	@$(MAKE) clean-registry
	@$(MAKE) purge-containerd
	@$(MAKE) teardown
	@$(MAKE) clean
	@echo "[reset-platform] Next: make build && make load && make install && make session"

# ---------------------------------------------------------------------------
# Local cleanup
# ---------------------------------------------------------------------------
#
# These targets clean files and images. They are intentionally separate from
# teardown so a developer can remove build products without disturbing a
# running cluster.

clean: ## Remove build artifacts (dist/, caches)
	rm -rf frontend/dist
	rm -rf tests/integration/e2e-evidence
	find . -type d -name __pycache__ ! -path ./.venv/\* -exec rm -rf {} + 2>/dev/null || true
	rm -f $(RUNTIME_CONSTRAINTS)
	rm -rf .pytest_cache .ruff_cache
	@echo "[clean] Build artifacts removed."

clean-deps: ## Remove installed dependencies (.venv, node_modules)
	rm -rf .venv lib/nodalarc.egg-info
	rm -rf frontend/node_modules
	@echo "[clean-deps] Dependencies removed."

clean-images: ## Remove all nodalarc Docker images
	@bash scripts/na-clean-images.sh

# clean-registry owns only external registry contents. K3s containerd cache
# cleanup belongs to purge-containerd so nuke can preserve required ordering.
clean-registry: ## Purge nodalarc images from REGISTRY_HOST
	@REGISTRY_HOST='$(REGISTRY_HOST)' bash scripts/clean-registry.sh

purge-containerd: ## Purge nodalarc images from K3s containerd caches
	@KUBECONFIG='$(KUBECONFIG)' NAMESPACE='$(NAMESPACE)' SUDO_CTR='$(SUDO_CTR)' bash scripts/na-purge-containerd.sh

# Ordering matters: remote containerd purge needs Node Agent pods alive, so
# nuke runs registry cleanup and remote cache purge before teardown.
nuke: ## Remove everything — registry + teardown + images + deps + artifacts
	@MODE='$(MODE)' REGISTRY_HOST='$(REGISTRY_HOST)' KUBECONFIG='$(KUBECONFIG)' NAMESPACE='$(NAMESPACE)' SUDO_CTR='$(SUDO_CTR)' bash scripts/na-nuke.sh
