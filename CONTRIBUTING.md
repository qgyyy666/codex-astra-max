# Contributing

Use Python 3.11 or newer. Work in a virtual environment and run the offline regression suite before opening a pull request.

```sh
python -m pip install -e .
python -m unittest discover -s tests -v
```

For a change to model selection or a Codex field, include the upstream configuration reference or a link to the corresponding tagged source. State the CLI or desktop engine version used. Changes to file handling should exercise an existing configuration with unrelated content, a second application of the profile, and restoration from the original backup.

The two language editions of the README share the same commands and defaults. Update both when user-visible behavior changes. Report issues with a minimal synthetic configuration and the relevant error message. Personal configurations, authentication data and complete session logs may contain private information.

## Optional hosted tests

The [GitHub Actions template](ci/github-actions.yml) runs the package tests on Windows, Linux and macOS. To enable it on a repository you maintain, copy it to `.github/workflows/tests.yml` and commit it using a GitHub login authorized to write workflows. The template requires read access to repository contents. Its test suite uses temporary directories and synthetic protocol responses. Publishing or using the profile works independently of this automation.

## Making a release

Update `__version__` in `src/codex_astra_max/__init__.py` and the changelog. Build the source distribution and wheel in a fresh environment, install the wheel in a clean environment, then run the tests and exercise `plan`, `apply` and `restore` against a disposable Codex home. When a real Codex installation is available, also run `doctor` for a project with known settings. Tag the reviewed commit with `v<version>` and publish release notes on GitHub.
