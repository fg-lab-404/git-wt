
.PHONY: all env _env-git env-python env-node news bump clean check test test-all-python

all: env

# `env-python` and `env-node` are independent; run them in parallel,
# then install the git hooks and the system tools.
env: _env-git
	$(MAKE) -j2 env-python env-node
	uv run prek install -c .pre-commit-config.yaml
	scripts/pre-commit-hook/system-tool.sh install shellcheck

_env-git:
	scripts/pre-commit-hook/set-up-worktree-hooks.sh

# env-python builds the Python env, then scripts/set-up-auto-venv writes the
# mise config, trusts it, and reports activation status so .venv auto-activates
# on cd.
env-python:
	uv lock
	uv sync
	@scripts/set-up-auto-venv

env-node:
	npm install

# MSG reaches towncrier exactly as typed.
override MSG := $(value MSG)
export MSG

# `news` writes changes/<id>.<TYPE>.md, where <id> is ID when given, else the
# number GitHub assigns to the next issue or PR. In a fork, that number comes
# from the parent repository. Without MSG it opens an editor.
news:
	id=$${ID:-$$(repo=$$(gh api 'repos/{owner}/{repo}' --jq '.parent.full_name // .full_name') \
		&& gh api "repos/$$repo/issues?state=all&per_page=1" --jq '(.[0].number // 0) + 1')} \
		&& uv run towncrier create $(if $(MSG),--content "$$MSG",--edit) "$$id.$(TYPE)"

bump:
	uv run --locked cz bump

clean:
	rm -rf .venv* node_modules .pytest_cache .ruff_cache .ty_cache .mypy_cache __pycache__

check:
	SKIP=no-commit-to-branch uv run prek run -c .pre-commit-config.yaml --all-files

PYTHON_VERSIONS := 3.12 3.13 3.14 3.15

pytest-on = UV_PROJECT_ENVIRONMENT=.venv$(subst .,,$(1)) uv run --no-active --python $(1) pytest

# PYTEST_PYTHON=3.13 runs pytest on Python 3.13 in .venv313.
test: check
	$(if $(PYTEST_PYTHON),$(call pytest-on,$(PYTEST_PYTHON)),uv run pytest)

test-all-python: check
	set -e; $(foreach v,$(PYTHON_VERSIONS),$(call pytest-on,$(v));)
