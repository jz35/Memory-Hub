# Contributing to Memory Hub · 贡献指南

English and Chinese are welcome. A useful first contribution is a small example where a conversation is missing, duplicated or attached to the wrong project. A two-line synthetic fixture is often more helpful than a long log.

欢迎使用中文或英文。建议从小范围问题开始，例如会话漏采、重复、项目归属错误。请用合成数据复现，避免上传真实会话或本机配置。

## Before you start

- Search [existing issues](https://github.com/jz35/Memory-Hub/issues). Discuss new dependencies, database migrations and protocol changes before investing in a large patch.
- For security problems use [private reporting](SECURITY.md). Follow our [community guidelines](CODE_OF_CONDUCT.md).
- Fork the repository, clone your fork and create a focused branch with `git switch -c fix/short-description`.

## Local development

Use Python 3.11+ and Node.js 22.12+ with npm. Run from the repository root. On Windows activate the environment with `.\.venv\Scripts\Activate.ps1` in PowerShell.

```bash
python -m venv .venv
source .venv/bin/activate
python -m pip install -e ".[dev]" "setuptools<81"
python -m ruff check src tests scripts packaging
python -m pytest -q
```

For frontend changes, run these commands from `frontend/`:

```bash
npm ci
npm run typecheck
npm test
npm run build
```

Edit `frontend/src` and rebuild the packaged interface. Inspect generated changes separately. Use the [synthetic demo](README.md#demo) to check the result. Do not point tests at your working archive. Keep live provider calls, desktop installation and external sync out of routine tests.

## Pull request checklist

1. Explain the behavior before and after. Add a regression test or describe a repeatable manual check.
2. Include the OS, commands and outcomes. Distinguish mocks from real agents. For UI changes add a screenshot with synthetic data.
3. Review `git diff --cached` for credentials, local paths and unrelated build products. Keep lockfiles aligned with dependency changes.
4. Update both READMEs for onboarding changes and add a short [changelog](CHANGELOG.md) entry for user-visible behavior. By contributing, you agree to license your contribution under [MIT](LICENSE).

提交前请说明修改前后的行为、验证环境和结果。界面截图只能使用合成数据。修改上手流程时同步更新中英文首页，用户可见的变化写入更新日志。贡献内容使用 MIT 许可。
