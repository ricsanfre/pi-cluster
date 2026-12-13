.EXPORT_ALL_VARIABLES:

RUNNER := ansible-runner/ansible-runner.sh
ANSIBLE_DIR := ansible
ANSIBLE_LOCAL_ROLES_DIR := $(HOME)/.ansible/roles
ANSIBLE_LOCAL_COLLECTIONS_DIR := $(HOME)/.ansible/collections

.DEFAULT_GOAL := help

.PHONY: \
	help \
	default \
	prepare-ansible \
	ansible-local-setup \
	ansible-local-galaxy \
	ansible-local-lint \
	ansible-local-syntax-check-external-services \
	uv-lock-check \
	check-runner-versions \
	check-secret-harness \
	lint \
	lint-ci \
	syntax-check-external-services \
	lint-fix-whitespace \
	clean \
	ansible-runner-setup \
	init \
	secret-files \
	os-upgrade \
	os-patch-cluster \
	external-setup \
	nodes-setup \
	dns-setup \
	pxe-setup \
	external-services \
	configure-os-backup \
	os-backup \
	k3s-install \
	k3s-config \
	k3s-bootstrap \
	k3s-bootstrap-dev \
	k3s-reset \
	external-services-reset \
	openwrt-certbot-tls \
	deploy-monitoring-agent \
	instrument-nodes \
	remove-instrumentation \
	shutdown-k3s-worker \
	shutdown-k3s-master \
	shutdown-picluster \
	deploy-vault \
	deploy-minio \
	deploy-rustfs \
	configure-minio \
	configure-vault \
	load-external-services-keys \
	get-pi-status

help: ## Show this help message
	@echo "Available targets:"
	@awk 'BEGIN {FS = ":.*##"} /^[a-zA-Z0-9][a-zA-Z0-9_.-]*:.*##/ {printf "  %-32s %s\n", $$1, $$2}' $(firstword $(MAKEFILE_LIST))

default: help ## Alias for help

prepare-ansible: ansible-runner-setup secret-files ## Bootstrap runner and generate secret files

ansible-local-setup: ## Create/update local UV-based Ansible environment and install Galaxy deps
	cd $(ANSIBLE_DIR) && uv sync --frozen
	$(MAKE) ansible-local-galaxy

ansible-local-galaxy: ## Install Ansible roles/collections using local UV env
	cd $(ANSIBLE_DIR) && mkdir -p $(ANSIBLE_LOCAL_ROLES_DIR) $(ANSIBLE_LOCAL_COLLECTIONS_DIR)
	cd $(ANSIBLE_DIR) && uv run ansible-galaxy role install -r requirements.yml --roles-path "$(ANSIBLE_LOCAL_ROLES_DIR)" --timeout 600
	cd $(ANSIBLE_DIR) && uv run ansible-galaxy collection install -r requirements.yml --collections-path "$(ANSIBLE_LOCAL_COLLECTIONS_DIR)"

ansible-local-lint: ansible-local-setup ## Run yamllint using local UV env
	cd $(ANSIBLE_DIR) && uv run yamllint .

ansible-local-syntax-check-external-services: ansible-local-galaxy ## Syntax-check external services playbook using local UV env
	cd $(ANSIBLE_DIR) && uv run ansible-playbook --syntax-check external_services.yml

uv-lock-check: ## Ensure uv.lock is in sync with pyproject.toml
	cd $(ANSIBLE_DIR) && uv lock --check

check-runner-versions: ## Ensure .mise.toml and the runner image match, and the image tags exist
	python3 scripts/check-runner-versions.py

check-secret-harness: ## Validate the Secret-access helper (compile + selftest)
	python3 -m py_compile scripts/k8s-secret.py
	@XDG_STATE_HOME=$$(mktemp -d) python3 scripts/k8s-secret.py selftest

lint: ## Run yamllint in the runner container
	$(RUNNER) yamllint .

lint-ci: lint ## CI-parity YAML lint

syntax-check-external-services: ansible-runner-setup ## Ansible syntax check for external services playbook
	cd ansible && ../$(RUNNER) ansible-playbook --syntax-check external_services.yml

lint-fix-whitespace: ## Trim trailing spaces and ensure newline at EOF for YAML files
	$(RUNNER) /bin/bash -lc 'cd /runner && find . -type f \( -name "*.yml" -o -name "*.yaml" \) ! -path "./.ansible/*" -print0 | xargs -0 sed -i -E "s/[[:space:]]+$$//"'
	$(RUNNER) /bin/bash -lc 'cd /runner && python3 -c "from pathlib import Path\nfor p in Path(\".\").rglob(\"*.yml\"):\n    if str(p).startswith(\".ansible/\"):\n        continue\n    b = p.read_bytes()\n    if b and not b.endswith(b\"\\n\"):\n        p.write_bytes(b + b\"\\n\")\nfor p in Path(\".\").rglob(\"*.yaml\"):\n    if str(p).startswith(\".ansible/\"):\n        continue\n    b = p.read_bytes()\n    if b and not b.endswith(b\"\\n\"):\n        p.write_bytes(b + b\"\\n\")"'

clean: k3s-reset external-services-reset ## Reset k3s and external services

ansible-runner-setup: ## Build and prepare ansible runner
	$(MAKE) -C ansible-runner

init: os-upgrade nodes-setup external-services configure-os-backup k3s-install k3s-bootstrap ## Full cluster initialization workflow

secret-files: ## Create encrypted/local secret files for Ansible runs
	$(RUNNER) ansible-playbook create_secret_files.yml

os-upgrade: ## Upgrade OS packages on target nodes (provisioning; refuses on a live cluster — use os-patch-cluster)
	$(RUNNER) ansible-playbook update.yml $(if $(FORCE),-e force_os_upgrade=true,)

os-patch-cluster: ## Rolling, quorum-safe OS patch of a live cluster (workers then control plane, one at a time)
	$(RUNNER) ansible-playbook os_patch_cluster.yml

external-setup: ## Configure external services host prerequisites
	$(RUNNER) ansible-playbook setup_picluster.yml --tags "external"

nodes-setup: ## Configure node prerequisites
	$(RUNNER) ansible-playbook setup_picluster.yml --tags "node"

zram-setup: ## Configure zram swap on control-plane nodes (cp only)
	$(RUNNER) ansible-playbook zram_setup.yml

dns-setup: ## Configure authoritative DNS
	$(RUNNER) ansible-playbook configure_dns_authoritative.yml

pxe-setup: ## Configure PXE server
	$(RUNNER) ansible-playbook configure_pxe_server.yml

external-services: ## Deploy and configure external services
	$(RUNNER) ansible-playbook external_services.yml

configure-os-backup: ## Configure node backup jobs
	$(RUNNER) ansible-playbook backup_configuration.yml

os-backup: ## Trigger restic backup on all cluster nodes
	$(RUNNER) ansible -b -m shell -a 'systemctl start restic-backup' picluster

k3s-install: ## Install k3s on cluster nodes
	$(RUNNER) ansible-playbook k3s_install.yml

k3s-config: ## Apply K3s server config with a rolling restart (no reinstall)
	$(RUNNER) ansible-playbook k3s_config.yml

k3s-bootstrap: ## Bootstrap k3s services and addons
	$(RUNNER) ansible-playbook k3s_bootstrap.yml

k3s-bootstrap-dev: ## Bootstrap k3s using dev overlay
	$(RUNNER) ansible-playbook k3s_bootstrap.yml -e overlay=dev

k3s-reset: ## Reset k3s from all nodes
	$(RUNNER) ansible-playbook k3s_reset.yml

external-services-reset: ## Reset external services
	$(RUNNER) ansible-playbook reset_external_services.yml

openwrt-certbot-tls: ## Generate gateway TLS certificate via certbot
	$(RUNNER) ansible-playbook generate_gateway_tls_certificate.yml
	./metal/openwrt/script/openwrt-deploy-tls.sh

deploy-monitoring-agent: ## Deploy monitoring agent
	$(RUNNER) ansible-playbook deploy_monitoring_agent.yml

instrument-nodes: ## Install/refresh the 5 s control-plane flight recorder on the Raspberry Pi nodes
	$(RUNNER) ansible-playbook setup_picluster.yml --tags "instrument"

remove-instrumentation: ## Remove the temporary control-plane flight recorder from the Raspberry Pi nodes
	$(RUNNER) ansible-playbook setup_picluster.yml --tags "instrument" -e flight_recorder_state=absent

shutdown-k3s-worker: ## Shutdown worker nodes in 1 minute
	$(RUNNER) ansible -b -m shell -a "shutdown -h 1 min" k3s_worker

shutdown-k3s-master: ## Shutdown master nodes in 1 minute
	$(RUNNER) ansible -b -m shell -a "shutdown -h 1 min" k3s_master

shutdown-picluster: ## Shutdown all cluster nodes in 1 minute
	$(RUNNER) ansible -b -m shell -a "shutdown -h 1 min" picluster

deploy-vault: ## Deploy Vault workloads
	$(RUNNER) ansible-playbook deploy_vault.yml

deploy-minio: ## Deploy MinIO workloads (legacy, use deploy-rustfs)
	$(RUNNER) ansible-playbook deploy_minio.yml

deploy-rustfs: ## Deploy RustFS S3 workloads
	$(RUNNER) ansible-playbook deploy_rustfs.yml

load-external-services-keys: ## Load external services keys into the cluster
	$(RUNNER) ansible-playbook load_external_services_keys.yml

get-pi-status: ## Get Raspberry Pi throttling status
	$(RUNNER) ansible -b -m shell -a "pi_throttling" raspberrypi

configure-minio: ## Configure MinIO Resoures (Terraform)
	$(RUNNER) ansible-playbook configure_minio.yml

configure-vault: ## Configure Vault (Terraform)
	$(RUNNER) ansible-playbook configure_vault.yml -e enable_kubernetes_auth=true
