#!/bin/sh
set -eu

profile_dir="${TAX_AGENTS_PROFILES_ROOT:-/data/profiles}/general"
mkdir -p "$profile_dir"
if [ ! -f "$profile_dir/profile.json" ]; then
    cp /image-defaults/profile.json "$profile_dir/profile.json"
fi

exec python -m tax_agents.server
