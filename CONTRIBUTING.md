# Contributing to `hermes-weixin-gateway`

Thanks for your interest in contributing! This repository prioritizes operational stability, zero-injection WeChat safety, and strict privilege isolation between admins and group members.

## Local Development Setup

```bash
python3 -m venv .venv
source .venv/bin/activate  # Windows PowerShell: .venv\Scripts\Activate.ps1
pip install -r requirements.txt
```

## Running Verification Checks

Before opening a pull request, verify all checks pass locally:

```bash
# Full unit + end-to-end test suite (no GUI, network, or real LLM required)
python -W error -m unittest discover -s . -p "test_*.py" -v

# Dashboard JS syntax check
node --check dashboard_ui/app.js

# Shell script syntax check
bash -n deploy/*.sh start_*.sh
```

## Code & Safety Conventions

- **Zero-build Dashboard UI**: `dashboard_ui/` stays pure static HTML/CSS/JS with zero CDN dependencies and **zero `innerHTML` / `outerHTML` / `document.write`** (enforced by static audit tests in `test_dashboard.py`).
- **Never kill a logged-in WeChat process**: Do not introduce `pkill wechat`, `killall wechat`, or equivalent commands into operational scripts or gateway code (enforced by `test_harness_e2e.py`).
- **LF line endings for scripts**: Keep all `.sh` files on LF (`.gitattributes` enforces this automatically).
- **No secrets or personal data**: Never commit real `config.json`, API keys, tokens, VPS IPs, real chat group names, or user IDs. Use neutral placeholders in tests and examples.
- **Test coverage**: Add focused unit or E2E tests for bug fixes and new behaviors, especially around permission boundaries, sanitization, and rate-limiting.
