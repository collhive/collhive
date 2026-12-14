"""Definitions: the format of an importable workspace or service.

``backend/schemas/definitions.py`` holds the models (the source of truth);
``definition.v1.json`` is the JSON Schema generated from them (``schema.py``);
``package.py`` reads and writes the file (a zip, or a bare ``definition.yaml``).
"""
