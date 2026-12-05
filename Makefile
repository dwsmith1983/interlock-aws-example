.PHONY: build-generator build-bronze build-interlock build-dashboard-api build-daily-sensor build-dashboard build-banking-generator build-banking-consumer build-banking-aggregator build-banking build-all tf-init tf-apply tf-destroy clean deploy restart-schedules

GENERATOR_DIR := generator
BRONZE_DIR := bronze_consumer
BUILD_DIR := build
DEPLOY_DIR := deploy/terraform
ENVIRONMENT := dev
AWS_REGION := ap-southeast-1

build-generator:
	@echo "Packaging telecom-generator Lambda..."
	@mkdir -p $(BUILD_DIR)
	@zip -r $(BUILD_DIR)/telecom-generator.zip $(GENERATOR_DIR) -x '$(GENERATOR_DIR)/__pycache__/*' '*.pyc'
	@echo "Built $(BUILD_DIR)/telecom-generator.zip"

build-bronze:
	@echo "Packaging bronze-consumer Lambda..."
	@mkdir -p $(BUILD_DIR)
	@zip -r $(BUILD_DIR)/bronze-consumer.zip $(BRONZE_DIR) -x '$(BRONZE_DIR)/__pycache__/*' '*.pyc'
	@echo "Built $(BUILD_DIR)/bronze-consumer.zip"

build-interlock:
	@echo "Building Interlock Lambda binaries..."
	@scripts/build_interlock.sh

build-dashboard-api:
	@echo "Packaging dashboard-api Lambda..."
	@mkdir -p $(BUILD_DIR)/dashboard-api-pkg
	@pip install -r lambdas/dashboard_api/requirements.txt -t $(BUILD_DIR)/dashboard-api-pkg --quiet
	@cp lambdas/dashboard_api/handler.py $(BUILD_DIR)/dashboard-api-pkg/
	@cd $(BUILD_DIR)/dashboard-api-pkg && zip -r ../dashboard-api.zip . -x '*/__pycache__/*' '*.pyc' '*/.dist-info/*'
	@rm -rf $(BUILD_DIR)/dashboard-api-pkg
	@echo "Built $(BUILD_DIR)/dashboard-api.zip"

build-daily-sensor:
	@echo "Packaging daily-sensor Lambda..."
	@mkdir -p $(BUILD_DIR)/daily-sensor-pkg
	@pip install -r lambdas/daily_sensor/requirements.txt -t $(BUILD_DIR)/daily-sensor-pkg --quiet
	@cp lambdas/daily_sensor/handler.py $(BUILD_DIR)/daily-sensor-pkg/
	@cd $(BUILD_DIR)/daily-sensor-pkg && zip -r ../daily-sensor.zip . -x '*/__pycache__/*' '*.pyc' '*/.dist-info/*'
	@rm -rf $(BUILD_DIR)/daily-sensor-pkg
	@echo "Built $(BUILD_DIR)/daily-sensor.zip"

build-dashboard:
	@echo "Building dashboard static site..."
	@cd dashboard && npm run build
	@echo "Dashboard built in dashboard/dist/"

# Banking pipeline build targets
build-banking-generator:
	@echo "Packaging banking-generator Lambda..."
	@mkdir -p $(BUILD_DIR)/banking-generator-pkg
	@cp banking/generator/handler.py $(BUILD_DIR)/banking-generator-pkg/
	@cd $(BUILD_DIR)/banking-generator-pkg && zip -r ../banking-generator.zip . -x "__pycache__/*" "*.pyc"
	@echo "  -> $(BUILD_DIR)/banking-generator.zip"

build-banking-consumer:
	@echo "Packaging banking-consumer Lambda..."
	@mkdir -p $(BUILD_DIR)/banking-consumer-pkg
	@cp banking/consumer/handler.py $(BUILD_DIR)/banking-consumer-pkg/
	@cd $(BUILD_DIR)/banking-consumer-pkg && zip -r ../banking-consumer.zip . -x "__pycache__/*" "*.pyc"
	@echo "  -> $(BUILD_DIR)/banking-consumer.zip"

build-banking-aggregator:
	@echo "Packaging banking-aggregator Lambda..."
	@mkdir -p $(BUILD_DIR)/banking-aggregator-pkg
	@cp banking/aggregator/handler.py $(BUILD_DIR)/banking-aggregator-pkg/
	@cd $(BUILD_DIR)/banking-aggregator-pkg && zip -r ../banking-aggregator.zip . -x "__pycache__/*" "*.pyc"
	@echo "  -> $(BUILD_DIR)/banking-aggregator.zip"

build-banking: build-banking-generator build-banking-consumer build-banking-aggregator
	@echo "Banking pipeline Lambda packages built."

build-all: build-generator build-bronze build-interlock build-daily-sensor build-banking
	@echo "All build artifacts ready in $(BUILD_DIR)/"

tf-init:
	cd $(DEPLOY_DIR) && terraform init

tf-apply:
	cd $(DEPLOY_DIR) && terraform apply

tf-destroy:
	cd $(DEPLOY_DIR) && terraform destroy

restart-schedules:
	@echo "Cycling EventBridge schedules..."
	@aws events disable-rule --name $(ENVIRONMENT)-telecom-cdr-schedule --region $(AWS_REGION)
	@sleep 2
	@aws events enable-rule --name $(ENVIRONMENT)-telecom-cdr-schedule --region $(AWS_REGION)
	@echo "EventBridge schedules restarted"

deploy: tf-apply restart-schedules
	@echo "Deploy complete — schedules are active"

clean:
	rm -rf $(BUILD_DIR)
