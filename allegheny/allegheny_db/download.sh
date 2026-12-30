#!/usr/bin/env bash
# Rebuild allegheny_db/data/ from the source: download the three 2014-2025 archive tables
# from the Western Pennsylvania Regional Data Center (CC0), check them against
# data/SHA256SUMS, and compress them.
#
#   allegheny/allegheny_db/download.sh <directory-for-the-raw-csv-files>
#
# The raw CSV files (157 MB) stay in the directory you name; only the .xz files (8.2 MB)
# belong in the repository. The three tables are frozen archives (last modified August
# 2025), so a checksum mismatch means the source changed: the script stops and the baked
# data stays as it was.
set -euo pipefail

if [ "$#" -ne 1 ]; then
    echo "usage: $0 <directory-for-the-raw-csv-files>" >&2
    exit 2
fi

raw_dir="$1"
here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
base_url="https://data.wprdc.org/datastore/dump"

# table name -> WPRDC resource id (dataset
# allegheny-county-restaurant-food-facility-inspection-violations). A function and not an
# associative array, so that the script also runs on the bash 3.2 that macOS ships.
resource_id() {
    case "$1" in
        inspections) echo "4ea730d8-2bf9-4783-b0a5-b41ed687097e" ;;  # Inspections (2014-2025)
        violations)  echo "1a1329e2-418c-4bd3-af2c-cc334e7559af" ;;  # Inspection Violations (2014-2025)
        facilities)  echo "112a3821-334d-4f3f-ab40-4de1220b1a0a" ;;  # Geocoded Food Facilities (as of 2025)
        *) echo "unknown table: $1" >&2; return 1 ;;
    esac
}

# GNU coreutils has sha256sum; macOS has shasum.
if command -v sha256sum > /dev/null 2>&1; then
    sha256_check() { sha256sum --check "$1"; }
elif command -v shasum > /dev/null 2>&1; then
    sha256_check() { shasum -a 256 --check "$1"; }
else
    echo "neither sha256sum nor shasum is installed: cannot check the downloads" >&2
    exit 1
fi
for tool in curl xz; do
    if ! command -v "$tool" > /dev/null 2>&1; then
        echo "$tool is not installed: this script needs curl and xz" >&2
        exit 1
    fi
done

mkdir -p "$raw_dir"
for table in inspections violations facilities; do
    echo "downloading $table ..."
    curl --fail --silent --show-error --user-agent "curl" \
        --output "$raw_dir/$table.csv" "$base_url/$(resource_id "$table")"
done

# Stops here, with the name of the file, when a download differs from the recorded one.
(cd "$raw_dir" && sha256_check "$here/data/SHA256SUMS")

for table in inspections violations facilities; do
    xz -9 -T1 --stdout "$raw_dir/$table.csv" > "$here/data/$table.csv.xz"
done
echo "wrote $here/data/{inspections,violations,facilities}.csv.xz"
