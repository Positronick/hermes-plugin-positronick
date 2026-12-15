"""Read YAML in a test the way stock Hermes does, without PyYAML.

Stock Hermes 0.23 carries PyYAML only transitively; stock 1.0 does not ship it at all (its venv has ``ruamel.yaml``). Both read
config through ``hermes_yaml`` (``import hermes_yaml as yaml`` at hermes_cli/config.py:30 in 0.23.6 and in 1.0.0 / 1.0.3; ``safe_load``
reads YAML 1.1 over ruamel's pure or C parser and raises ruamel's ``YAMLError``: hermes_yaml.py:28-37 in 0.23.6, :82-92 in 1.0.3).

So: use ``hermes_yaml`` when it is on the path (it is whenever the run has PYTHONPATH=<a Hermes tree>), else ``ruamel.yaml`` set
to the same YAML 1.1 safe load. Never ``import yaml`` (tests/test_no_pyyaml_import.py fails the suite on it).
"""

try:
    import hermes_yaml as _hermes_yaml
except ImportError:  # no Hermes tree on the path: read it the way hermes_yaml does, straight from ruamel
    _hermes_yaml = None

from ruamel.yaml.error import YAMLError  # the class hermes_yaml raises (hermes_yaml.py imports it from here)

HERMES_YAML = _hermes_yaml is not None


def safe_load(text):
    if _hermes_yaml is not None:
        return _hermes_yaml.safe_load(text)
    from ruamel.yaml import YAML
    reader = YAML(typ="safe", pure=True)
    reader.version = (1, 1)
    return reader.load(text)
