"""Loads config.yaml and resolves paths relative to the project root."""
import os
import logging
import warnings
import yaml

try:
    from dotenv import load_dotenv
    load_dotenv()  # loads a .env file in the project root, if present
except ImportError:
    pass

# The google-genai SDK prints a notice about automatic function calling (AFC) on
# every direct generate_content() call, regardless of whether tools/functions are
# in use. Clip Forge never declares tools, so this notice never applies here - it's
# pure console noise. Suppress it (covers both the warnings-module and logging-based
# code paths, since the SDK's exact mechanism can change between versions).
warnings.filterwarnings("ignore", message=r".*[Aa]utomatic function calling.*")
logging.getLogger("google_genai").setLevel(logging.ERROR)
logging.getLogger("google_genai.models").setLevel(logging.ERROR)

ROOT = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(ROOT, "config.yaml")


def _abs(path):
    if path is None:
        return None
    return path if os.path.isabs(path) else os.path.normpath(os.path.join(ROOT, path))


def _strip_strings(obj):
    """Recursively strip leading/trailing whitespace from every string value in the
    config. A stray trailing space (e.g. after editing config.yaml by hand) in a
    field like gemini.model gets sent verbatim to APIs and causes confusing errors
    like 'unexpected model name format' - this makes that class of mistake harmless.
    """
    if isinstance(obj, str):
        return obj.strip()
    if isinstance(obj, dict):
        return {k: _strip_strings(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_strip_strings(v) for v in obj]
    return obj


def load_config():
    with open(CONFIG_PATH, "r", encoding="utf-8") as f:
        cfg = yaml.safe_load(f)
    cfg = _strip_strings(cfg)

    for key in ("inbox", "converted", "thumbnails", "logs"):
        cfg["paths"][key] = _abs(cfg["paths"][key])
        os.makedirs(cfg["paths"][key], exist_ok=True)
    cfg["paths"]["db"] = _abs(cfg["paths"]["db"])
    os.makedirs(os.path.dirname(cfg["paths"]["db"]), exist_ok=True)

    if cfg["video"].get("overlay_image"):
        cfg["video"]["overlay_image"] = _abs(cfg["video"]["overlay_image"])

    return cfg


def save_config(cfg):
    with open(CONFIG_PATH, "w", encoding="utf-8") as f:
        yaml.safe_dump(cfg, f, sort_keys=False)


def load_config_roundtrip():
    """Loads config.yaml using ruamel.yaml instead of plain PyYAML. Unlike
    load_config() above, the object returned here preserves every comment and
    formatting detail exactly as authored, and individual values can be changed
    without disturbing anything else - used by the Settings page so editing one
    field via the dashboard doesn't wipe out the file's comments.
    """
    from ruamel.yaml import YAML
    yaml_rt = YAML()
    yaml_rt.preserve_quotes = True
    yaml_rt.indent(mapping=2, sequence=4, offset=2)
    with open(CONFIG_PATH, "r", encoding="utf-8") as f:
        data = yaml_rt.load(f)
    return yaml_rt, data


def save_config_roundtrip(yaml_rt, data):
    # newline="" avoids Python's own newline translation stacking on top of
    # whatever ruamel.yaml writes, which is what caused the doubled-blank-line
    # bug in the old raw text editor.
    with open(CONFIG_PATH, "w", encoding="utf-8", newline="") as f:
        yaml_rt.dump(data, f)
