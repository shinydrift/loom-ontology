# Making a release

1. In a pull request, set `version` in `pyproject.toml` and add a dated section to `CHANGELOG.md`.
   If dependencies should move, refresh the tested versions:

   ```bash
   uv pip compile pyproject.toml --all-extras --universal --python-version 3.11 \
     --no-emit-package loom-ontology --no-annotate -o constraints.txt --upgrade
   ```

2. Once it is merged, tag that commit on `main`:

   ```bash
   git tag v0.1.0 && git push origin v0.1.0
   ```

The `Release` workflow checks that the tag, the version and the changelog agree and that the commit is
on `main`, runs the tests, and publishes a GitHub release with the wheel, the source and
`constraints.txt`. Nothing is sent to PyPI.

`main` is tested with `constraints.txt`. A weekly run without it, `Newest dependencies`, shows when a
new release of something Loom depends on would break it.
