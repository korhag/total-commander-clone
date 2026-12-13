# Waypane project rules

## Versioning and changelog

Every completed application change set must include one version bump and a
matching dated entry in `CHANGELOG.md`. This includes internal improvements,
performance work, and fixes. Changes limited to documentation, tests, or
project rules do not need a bump.

1. Check the current `APP_VERSION` in `app_version.py` and the newest numbered
   changelog entry before starting. Keep related edits and their follow-up
   fixes together until the change set is complete.
2. Use [Semantic Versioning](https://semver.org/). Choose the highest applicable
   change level, resetting lower components to zero. Use PATCH for fixes,
   reliability, performance, and internal improvements, MINOR for compatible
   features and substantial enhancements, and MAJOR for breaking changes.
3. Set `APP_VERSION` once in `app_version.py`. Keep the window title, Help →
   About, Qt application metadata, and update tooling tied to that value.
   Avoid duplicating version literals in application or build code.
4. Follow [Keep a Changelog](https://keepachangelog.com/en/1.1.0/). Insert
   `## [x.y.z] - YYYY-MM-DD` with the completion date immediately below the
   `## [Unreleased]` section. Keep versions unique and newest first. Preserve
   previous entries. Move only the completed work out of Unreleased, leaving
   unrelated work in progress there. Leave the section empty when there is
   no pending work.
5. Use only applicable headings from Added, Changed, Deprecated, Removed,
   Fixed, and Security. Write concise bullets in the existing style with a
   bold feature name and a plain-language description of the user impact.
6. Before finishing, review the diff to confirm the version and notes cover
   the completed work. Run the following check from the project root along
   with the relevant application tests. Report the resulting version and
   verification outcome in the final response.

   ```sh
   python -m unittest discover -s tests -p test_versioning.py
   ```
