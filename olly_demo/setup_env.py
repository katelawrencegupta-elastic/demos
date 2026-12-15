#!/usr/bin/env python3
"""Prompt for an Elasticsearch API key (hidden input) and store it in .env."""
import getpass
import json
import os
import urllib.request
import urllib.error
import sys

# usage: setup_env.py                         -> .env for the main demo project
#        setup_env.py .env.empty <es_url>     -> a second (test) project, used with ENV_FILE=.env.empty
ES_URL = (sys.argv[2] if len(sys.argv) > 2 else "https://klgollydemo-f21bf2.es.us-east-1.aws.elastic.cloud:443").rstrip("/")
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
