# Contributing

- Use Python 3.11+; Python 3.12 is recommended.
- Do not commit runtime data, settings, API keys, sessions, browser profiles, logs, personal workspaces, or generated test artifacts.
- Run the regression scripts before submitting a change.
- Describe the change, its impact, and how it was tested.
- For browser automation tests, use a disposable profile and an isolated CDP port. Never attach tests to the user's running browser.
- Keep the CDP engine and its tool schemas compatible unless a change explicitly requires otherwise.
