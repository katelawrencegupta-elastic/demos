#!/usr/bin/env python3
"""Prompt for an Elasticsearch API key (hidden input) and store it in .env."""
import getpass
import json
import os
import urllib.request
import urllib.error
import sys

# usage: setup_env.py [env_file] [es_url]
#   env_file defaults to .env (main demo project); use e.g. .env.test for a second project, then ENV_FILE=.env.test
#   es_url   is taken from the 2nd argument, else $ELASTICSEARCH_URL, else prompted (no project URL is hardcoded)
ES_URL = (sys.argv[2] if len(sys.argv) > 2 else os.environ.get("ELASTICSEARCH_URL") or input("Elasticsearch URL (https://<project>.es.<region>...:443): ")).strip().rstrip("/")
if not ES_URL.startswith("https://"):
    raise SystemExit("Elasticsearch URL must start with https://")
ENV_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), sys.argv[1] if len(sys.argv) > 1 else ".env")


def main():
    api_key = getpass.getpass("Elasticsearch API key (input hidden): ").strip()
    if not api_key:
        raise SystemExit("No key entered; nothing written.")

    # Verify the key before saving it.
    req = urllib.request.Request(ES_URL, headers={"Authorization": f"ApiKey {api_key}"})
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            info = json.load(r)
        print(f"Connected: cluster '{info.get('cluster_name')}', version {info['version']['number']}")
    except urllib.error.HTTPError as e:
        print(f"Warning: cluster returned HTTP {e.code}; the key may be invalid.")
        if input("Save anyway? [y/N] ").strip().lower() != "y":
            raise SystemExit("Aborted; nothing written.")
    except Exception as e:
        print(f"Warning: could not reach cluster ({e}).")
        if input("Save anyway? [y/N] ").strip().lower() != "y":
            raise SystemExit("Aborted; nothing written.")

    fd = os.open(ENV_PATH, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(f"ELASTICSEARCH_URL={ES_URL}\nELASTICSEARCH_API_KEY={api_key}\n")
    print(f"Wrote {ENV_PATH} (permissions 600)")


if __name__ == "__main__":
    main()
