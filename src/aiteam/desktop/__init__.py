"""Desktop distribution and window entry points."""

# Cold starts can spend more than the normal client timeout importing the bundled API.
SERVICE_START_TIMEOUT = 300
