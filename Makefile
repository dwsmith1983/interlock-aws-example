.PHONY: build-generator build-bronze build-interlock build-dashboard-api build-daily-sensor build-run-calendar build-rollup build-dashboard build-all tf-init tf-apply tf-destroy clean deploy restart-schedules test lint tf-check check-interlock-ref render check-configs check-teardown verify \
	check-readonly check-rule-dimensions check-config-index check-watchdog-policy check-alarm-history check-read-capacity \
	check-sns-topics check-throttled-alerts check-watchdog-heartbeat check-event-sink-dlq check-restore check-region-guard

SHELL := bash

GENERATOR_DIR := generator
BRONZE_DIR := bronze_consumer
BUILD_DIR := build
DEPLOY_DIR := deploy/terraform
ENVIRONMENT ?= dev

# The region comes from the stack's aws_region output, read when a recipe
# needs it, so make deploy reads it after terraform apply. With a recursive =, a
# plain make ignores an AWS_REGION exported in the shell, while make -e takes
# it. make X AWS_REGION=... still overrides the output. Unexported, so recipes
# that never use it do not run terraform output for their environment. The
# targets that need it pass it by flag.
AWS_REGION = $(shell terraform -chdir=$(DEPLOY_DIR) output -raw aws_region 2>/dev/null)
unexport AWS_REGION
REGION_GUARD = $(if $(AWS_REGION),,$(error no aws_region output: needs terraform on the host, make tf-init and an applied stack (one make tf-apply creates the output), or pass AWS_REGION=<region>))

# Interlock v0.12.0, the commit the module source and the Lambda binaries both come from.
# deploy/terraform/interlock.tf must pin the same ref (make check-interlock-ref).
INTERLOCK_REF := 738e462d0c3a311cdbb403ef6d340433b204db05
INTERLOCK_REPO := https://github.com/dwsmith1983/interlock.git
INTERLOCK_SOURCE := git::$(INTERLOCK_REPO)//deploy/terraform?ref=$(INTERLOCK_REF)
INTERLOCK_HANDLERS := stream-router orchestrator sla-monitor watchdog event-sink alert-dispatcher

# golang:1.26.11, pinned by index digest.
GO_IMAGE := golang:1.26.11@sha256:dd1390438221f8eeb6ac8d2c298a22a55a7212a09d2e66bee100f6103e036d62
PY_IMAGE := python:3.12-slim
TF_IMAGE := hashicorp/terraform:1.17.2
RUFF_VERSION := 0.17.6
PYTEST_VERSION := 9.2.0
MOTO_VERSION := 5.2.7
BOTO3_VERSION := 1.44.19

# Streams tracked and new files, less tracked files deleted from the working
# tree, into a throwaway container. Gitignored files (build output,
# terraform.tfvars, state) never leave the host. Recipes that pipe it start
# with set -o pipefail.
GIT_FILES = git -c core.quotepath=off ls-files $(1) | LC_ALL=C sort
SRC_TAR := LC_ALL=C comm -23 <($(call GIT_FILES,-co --exclude-standard)) <($(call GIT_FILES,-d)) | tar -T - -cf -
DOCKER_RUN := docker run --rm -i --memory 2g --cpus 2
UNPACK := set -e; mkdir /w; cd /w; tar -xf -

# make render writes the pipeline files and the mapping file the module reads
# (pipelines_path and mapping_file in interlock.tf) here.
RENDERED_DIR := $(BUILD_DIR)/rendered
SFN_TIMEOUT_SECONDS := $(shell awk '$$1 == "sfn_timeout_seconds" {print $$3}' $(DEPLOY_DIR)/interlock.tf)

# The Lambda zips terraform hashes with filebase64sha256: the example's, named
# in the .tf files, and interlock's handlers. STUB_ZIPS creates any that are
# missing as empty stand-ins.
LAMBDA_ZIPS = $(shell grep -ho 'build/[a-z-]*\.zip' $(DEPLOY_DIR)/*.tf) $(INTERLOCK_HANDLERS:%=$(BUILD_DIR)/interlock/%.zip)
STUB_ZIPS = for f in $(LAMBDA_ZIPS); do [ -e $$f ] || { mkdir -p $$(dirname $$f) && : >$$f; }; done

check-interlock-ref:
	@[[ "$(INTERLOCK_REF)" =~ ^[0-9a-f]{40}$$ ]] || \
		{ echo "INTERLOCK_REF must be a full 40-character commit sha, not '$(INTERLOCK_REF)'" >&2; exit 1; }
	@grep -Fqx '  source = "$(INTERLOCK_SOURCE)"' $(DEPLOY_DIR)/interlock.tf || \
		{ echo "$(DEPLOY_DIR)/interlock.tf must set source = \"$(INTERLOCK_SOURCE)\"" >&2; exit 1; }
	@echo "interlock.tf pins INTERLOCK_REF $(INTERLOCK_REF)"

# The generator reads the scenario plan, so pipelines/ goes into the zip too.
build-generator:
	@echo "Packaging feed-generator Lambda..."
	@mkdir -p $(BUILD_DIR)
	@rm -f $(BUILD_DIR)/feed-generator.zip
	@zip -r $(BUILD_DIR)/feed-generator.zip $(GENERATOR_DIR) pipelines -x '*/__pycache__/*' '*.pyc' '*/tests/*'
	@echo "Built $(BUILD_DIR)/feed-generator.zip"

# The consumer imports pipelines/ at init, so it goes into the zip; a stale
# zip is removed first, since zip -r only adds to one.
build-bronze:
	@echo "Packaging bronze-consumer Lambda..."
	@mkdir -p $(BUILD_DIR)
	@rm -f $(BUILD_DIR)/bronze-consumer.zip
	@zip -r $(BUILD_DIR)/bronze-consumer.zip $(BRONZE_DIR) pipelines -x '*/__pycache__/*' '*.pyc' '*/tests/*'
	@zipinfo -1 $(BUILD_DIR)/bronze-consumer.zip | awk '/(^|\/)tests\// {bad = 1} $$0 ~ /^pipelines\/(render|scenario|timing)\.py$$/ {ok++} END {exit bad || ok != 3}' || \
		{ echo "$(BUILD_DIR)/bronze-consumer.zip must hold pipelines/render.py, scenario.py and timing.py and no tests" >&2; exit 1; }
	@echo "Built $(BUILD_DIR)/bronze-consumer.zip"

# Builds the six handlers with interlock's own deploy/build.sh at INTERLOCK_REF.
# Only the zips come out, into build/interlock, with .ref naming the commit,
# written last. A finished build at INTERLOCK_REF is kept: every build gives
# new zip bytes, which would make each plan update the six Lambdas.
build-interlock: check-interlock-ref
	@ok=1; for h in $(INTERLOCK_HANDLERS); do [[ -s $(BUILD_DIR)/interlock/$$h.zip ]] || ok=0; done; \
	if [[ $$ok == 1 && "$$(cat $(BUILD_DIR)/interlock/.ref 2>/dev/null)" == "$(INTERLOCK_REF)" ]]; then \
		echo "$(BUILD_DIR)/interlock is already built at INTERLOCK_REF $(INTERLOCK_REF)"; exit 0; fi; \
	echo "Building the interlock Lambdas at INTERLOCK_REF $(INTERLOCK_REF)..."; \
	mkdir -p $(BUILD_DIR)/interlock; \
	docker run --rm --memory 4g --cpus 4 -v "$(CURDIR)/$(BUILD_DIR)/interlock:/out" $(GO_IMAGE) sh -c '\
		set -e; find /out \( -name "*.zip" -o -name .ref \) -delete; \
		apt-get update -qq; apt-get install -y -qq zip >/dev/null; \
		git init -q /src; cd /src; git fetch -q --depth 1 $(INTERLOCK_REPO) $(INTERLOCK_REF); git checkout -q FETCH_HEAD; \
		deploy/build.sh; \
		for h in $(INTERLOCK_HANDLERS); do cp deploy/dist/$$h.zip /out/; done; \
		echo $(INTERLOCK_REF) > /out/.ref; \
		chown $(shell id -u):$(shell id -g) /out/*.zip /out/.ref'

build-dashboard-api:
	@echo "Packaging dashboard-api Lambda..."
	@mkdir -p $(BUILD_DIR)/dashboard-api-pkg
	@pip install -r lambdas/dashboard_api/requirements.txt -t $(BUILD_DIR)/dashboard-api-pkg --quiet
	@cp lambdas/dashboard_api/handler.py $(BUILD_DIR)/dashboard-api-pkg/
	@cd $(BUILD_DIR)/dashboard-api-pkg && zip -r ../dashboard-api.zip . -x '*/__pycache__/*' '*.pyc' '*/.dist-info/*'
	@rm -rf $(BUILD_DIR)/dashboard-api-pkg
	@echo "Built $(BUILD_DIR)/dashboard-api.zip"

# The daily sensor imports pipelines/, so it goes into the zip; boto3 comes
# with the runtime. A stale zip is removed first.
build-daily-sensor:
	@echo "Packaging daily-sensor Lambda..."
	@mkdir -p $(BUILD_DIR)
	@rm -f $(BUILD_DIR)/daily-sensor.zip
	@zip -r $(BUILD_DIR)/daily-sensor.zip lambdas/__init__.py lambdas/daily_sensor pipelines -x '*/__pycache__/*' '*.pyc' '*/tests/*'
	@zipinfo -1 $(BUILD_DIR)/daily-sensor.zip | awk '/(^|\/)tests\// {bad = 1} $$0 ~ /^(lambdas\/daily_sensor\/handler|pipelines\/(scenario|render|timing))\.py$$/ {ok++} END {exit bad || ok != 4}' || \
		{ echo "$(BUILD_DIR)/daily-sensor.zip must hold its handler and pipelines/ and no tests" >&2; exit 1; }
	@echo "Built $(BUILD_DIR)/daily-sensor.zip"

# The run calendar imports pipelines/ too, packed the same way.
build-run-calendar:
	@echo "Packaging run-calendar Lambda..."
	@mkdir -p $(BUILD_DIR)
	@rm -f $(BUILD_DIR)/run-calendar.zip
	@zip -r $(BUILD_DIR)/run-calendar.zip lambdas/__init__.py lambdas/run_calendar pipelines -x '*/__pycache__/*' '*.pyc' '*/tests/*'
	@zipinfo -1 $(BUILD_DIR)/run-calendar.zip | awk '/(^|\/)tests\// {bad = 1} $$0 ~ /^(lambdas\/run_calendar\/handler|pipelines\/(scenario|render|timing))\.py$$/ {ok++} END {exit bad || ok != 4}' || \
		{ echo "$(BUILD_DIR)/run-calendar.zip must hold its handler and pipelines/ and no tests" >&2; exit 1; }
	@echo "Built $(BUILD_DIR)/run-calendar.zip"

# One zip for every rollup function (rollup.tf), packed the same way.
build-rollup:
	@echo "Packaging rollup Lambda..."
	@mkdir -p $(BUILD_DIR)
	@rm -f $(BUILD_DIR)/rollup.zip
	@zip -r $(BUILD_DIR)/rollup.zip lambdas/__init__.py lambdas/rollup pipelines -x '*/__pycache__/*' '*.pyc' '*/tests/*'
	@zipinfo -1 $(BUILD_DIR)/rollup.zip | awk '/(^|\/)tests\// {bad = 1} $$0 ~ /^(lambdas\/rollup\/handler|pipelines\/(scenario|render|timing))\.py$$/ {ok++} END {exit bad || ok != 4}' || \
		{ echo "$(BUILD_DIR)/rollup.zip must hold its handler and pipelines/ and no tests" >&2; exit 1; }
	@echo "Built $(BUILD_DIR)/rollup.zip"

build-dashboard:
	@echo "Building dashboard static site..."
	@cd dashboard && npm run build
	@echo "Dashboard built in dashboard/dist/"

build-all: build-generator build-bronze build-interlock build-daily-sensor build-run-calendar build-rollup
	@echo "All build artifacts ready in $(BUILD_DIR)/"

tf-init:
	cd $(DEPLOY_DIR) && terraform init

# Runs build-all first, so a stale zip is never deployed: the example's zips
# are rebuilt, and the interlock ones unless already built at INTERLOCK_REF.
tf-apply: build-all check-configs
	cd $(DEPLOY_DIR) && terraform apply

# Destroy only hashes the Lambda zips, so after make clean or on a fresh clone
# empty stand-ins take their place, without .ref, and a zip already built is
# left alone. build/rendered comes from make render if it is missing.
tf-destroy:
	$(STUB_ZIPS)
	[[ -f $(RENDERED_DIR)/environment ]] || $(MAKE) render
	cd $(DEPLOY_DIR) && terraform destroy

# Runs make tf-destroy in the Go image, which has make and git, with a stub
# terraform and docker first on PATH (deploy/check_teardown.sh).
check-teardown:
	set -o pipefail; $(SRC_TAR) | $(DOCKER_RUN) $(GO_IMAGE) sh -c '$(UNPACK); sh deploy/check_teardown.sh'

# The rate() rules: the generator and the run calendar's two jobs (run_calendar.tf).
SCHEDULE_RULES := feed-generator-schedule run-calendar-runs run-calendar-stops

restart-schedules:
	$(REGION_GUARD)@echo "Cycling EventBridge schedules..."
	@for rule in $(SCHEDULE_RULES); do \
		name=$(ENVIRONMENT)-$$rule; \
		aws events disable-rule --name $$name --region $(AWS_REGION) && sleep 2 && \
		aws events enable-rule --name $$name --region $(AWS_REGION) || \
			{ echo "$$name may be left disabled; if so, rerunning make restart-schedules enables it." >&2; exit 1; }; \
	done
	@echo "EventBridge schedules restarted"

deploy: tf-apply restart-schedules
	@echo "Deploy complete — schedules are active"

clean:
	rm -rf $(BUILD_DIR)

# The lambdas/dashboard_api tests come back with the dashboard after v0.12.0.
test:
	set -o pipefail; $(SRC_TAR) | $(DOCKER_RUN) $(PY_IMAGE) sh -c '$(UNPACK); \
		pip install -q --root-user-action=ignore boto3==$(BOTO3_VERSION) pytest==$(PYTEST_VERSION) "moto[dynamodb,s3]==$(MOTO_VERSION)"; \
		python -m pytest -q -p no:cacheprovider bronze_consumer generator pipelines lambdas/daily_sensor lambdas/run_calendar lambdas/rollup harness'

# Runs python -m $(1) from harness/ in a container, with $(2) as more docker
# flags. Credentials, ENVIRONMENT and SINCE reach docker as variables by name,
# never in the command; --init and exec let Ctrl-C reach Python. SINCE
# (YYYY-MM-DDTHH:MM:SSZ) defaults to the earliest event.
HARNESS = $(REGION_GUARD)set -o pipefail; creds=$$(aws configure export-credentials --format env) && unset AWS_SESSION_TOKEN && \
	eval "$$creds" && $(SRC_TAR) | $(DOCKER_RUN) --init -e AWS_ACCESS_KEY_ID -e AWS_SECRET_ACCESS_KEY \
	-e AWS_SESSION_TOKEN -e AWS_REGION=$(AWS_REGION) -e ENVIRONMENT -e SINCE $(2) $(PY_IMAGE) sh -c '$(UNPACK); \
	pip install -q --root-user-action=ignore --disable-pip-version-check boto3==$(BOTO3_VERSION); \
	exec python -m $(1) --environment "$$ENVIRONMENT" --since "$$SINCE"'
READONLY_CHECKS := rule-dimensions config-index watchdog-policy alarm-history read-capacity sns-topics
CHANGING_CHECKS := throttled-alerts watchdog-heartbeat event-sink-dlq restore
HARNESS_TARGETS := verify check-readonly $(READONLY_CHECKS:%=check-%) $(CHANGING_CHECKS:%=check-%)
SINCE ?=
CONFIRM ?=
$(HARNESS_TARGETS): export ENVIRONMENT := $(ENVIRONMENT)
$(HARNESS_TARGETS): export SINCE := $(SINCE)
$(CHANGING_CHECKS:%=check-%): export CONFIRM := $(CONFIRM)

# Judges the events table against the scenario plan (harness/verify.py), with
# reads only.
verify:
	@$(call HARNESS,harness.verify)

# Live checks with read calls only (harness/readonly.py), one per target.
$(READONLY_CHECKS:%=check-%):
	@$(call HARNESS,harness.check $(@:check-%=%))

# The read-only checks in order in one container, stopping at the first failure
# and running on past one not judged.
check-readonly:
	@$(call HARNESS,harness.check $(READONLY_CHECKS))

# Checks that change the stack (harness/changing.py), refused without
# CONFIRM=1, which only these targets pass to the container. check-restore
# puts back what a stopped check recorded in harness/open.json.
$(CHANGING_CHECKS:%=check-%):
	@$(call HARNESS,harness.check $(@:check-%=%),-e CONFIRM)

lint:
	set -o pipefail; $(SRC_TAR) | $(DOCKER_RUN) $(PY_IMAGE) sh -c '$(UNPACK); \
		pip install -q --root-user-action=ignore ruff==$(RUFF_VERSION); \
		ruff check --no-cache .'

# Renders in a container and streams the files back, replacing the directory
# whole so a removed pipeline leaves no file behind.
render:
	rm -rf $(RENDERED_DIR) && mkdir -p $(RENDERED_DIR)
	set -o pipefail; $(SRC_TAR) | $(DOCKER_RUN) $(PY_IMAGE) sh -c '$(UNPACK); \
		python -m pipelines.render --environment "$(ENVIRONMENT)" --out /tmp/rendered; \
		tar -C /tmp/rendered -cf - .' | tar -C $(RENDERED_DIR) -xf -

# terraform validate never reads the pipeline files. This loads them with the
# config checks of interlock's Lambdas at INTERLOCK_REF, which reject a bad
# row as CONFIG_INVALID at run time.
check-configs: check-interlock-ref render
	set -o pipefail; tar -cf - deploy/configcheck/main.go $(RENDERED_DIR)/pipelines | $(DOCKER_RUN) $(GO_IMAGE) sh -c '$(UNPACK); \
		git init -q /src; cd /src; git fetch -q --depth 1 $(INTERLOCK_REPO) $(INTERLOCK_REF); git checkout -q FETCH_HEAD; \
		mkdir cmd/configcheck; cp /w/deploy/configcheck/main.go cmd/configcheck/; \
		go run ./cmd/configcheck -sfn-timeout $(SFN_TIMEOUT_SECONDS)s /w/$(RENDERED_DIR)/pipelines/*.yaml'

# Empty stub zips stand in for the Lambda packages that filebase64sha256 reads.
tf-check: check-interlock-ref check-configs
	set -o pipefail; $(SRC_TAR) | $(DOCKER_RUN) --entrypoint sh $(TF_IMAGE) -c '$(UNPACK); \
		$(STUB_ZIPS); \
		terraform fmt -check -recursive $(DEPLOY_DIR); \
		terraform -chdir=$(DEPLOY_DIR) init -backend=false -input=false -no-color >/dev/null; \
		terraform -chdir=$(DEPLOY_DIR) validate -no-color'

# Dry runs restart-schedules, verify and deploy in the Go image, which has no
# terraform, so the aws_region output is missing. The script then puts a stub
# terraform on PATH to stand in for an applied stack.
check-region-guard:
	set -o pipefail; $(SRC_TAR) | $(DOCKER_RUN) $(GO_IMAGE) sh -c '$(UNPACK); \
		if command -v terraform; then echo "terraform must not be installed here" >&2; exit 1; fi; \
		sh deploy/check_region_guard.sh'
