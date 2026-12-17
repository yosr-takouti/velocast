"""Fetch new BIXI trip files into S3, then start a retrain.

Sources, in order of preference:
  1. VELOCAST_BIXI_URLS: explicit file URLs, comma separated (CSV or ZIP)
  2. the CKAN API of the Montréal open data portal: every CSV or ZIP
     resource of the dataset VELOCAST_BIXI_DATASET

A manifest (raw/bixi/_manifest.json in S3) remembers what was already
fetched and when the source last changed, so a file is downloaded only once
and again only if it was updated. ZIP files are unpacked and only their CSV
files are kept. When something new arrived, a retrain Job is created from
the velocast-retrain CronJob (--trigger-retrain).

Usage:
    velocast-fetch --dry-run
    velocast-fetch --trigger-retrain
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import tempfile
import zipfile
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from urllib.parse import urlparse

import requests

log = logging.getLogger("velocast.fetch")

CKAN_BASE = "https://donnees.montreal.ca"
DATASET = "bixi-historique-des-deplacements"
PREFIX = "raw/bixi/"
MANIFEST = PREFIX + "_manifest.json"


@dataclass
class Resource:
    key: str  # stable id: CKAN resource id or the URL
    url: str
    version: str  # last_modified, or the URL when unknown

    @property
    def filename(self) -> str:
        return PurePosixPath(urlparse(self.url).path).name or self.key


def list_resources(session=requests) -> list[Resource]:
    explicit = [u.strip() for u in os.getenv("VELOCAST_BIXI_URLS", "").split(",") if u.strip()]
    if explicit:
        return [Resource(key=u, url=u, version=u) for u in explicit]

    base = os.getenv("VELOCAST_CKAN_BASE", CKAN_BASE)
    dataset = os.getenv("VELOCAST_BIXI_DATASET", DATASET)
    resp = session.get(f"{base}/api/3/action/package_show", params={"id": dataset}, timeout=30)
    resp.raise_for_status()
    out = []
    for r in resp.json()["result"]["resources"]:
        fmt = (r.get("format") or "").lower()
        url = r.get("url") or ""
        if fmt in {"csv", "zip"} or url.lower().endswith((".csv", ".zip")):
            out.append(Resource(key=r["id"], url=url,
                                version=r.get("last_modified") or r.get("created") or url))
        else:
            log.info("skipping resource %s (format %s)", r.get("name"), fmt or "unknown")
    return out


def load_manifest(s3, bucket: str) -> dict:
    from botocore.exceptions import ClientError

    try:
        return json.loads(s3.get_object(Bucket=bucket, Key=MANIFEST)["Body"].read())
    except ClientError as exc:
        if exc.response["Error"]["Code"] in {"NoSuchKey", "404"}:
            return {}
        raise


def download(url: str, dest: Path, session=requests) -> Path:
    with session.get(url, stream=True, timeout=300) as resp:
        resp.raise_for_status()
        with open(dest, "wb") as fh:
            for chunk in resp.iter_content(chunk_size=1 << 20):
                fh.write(chunk)
    return dest


def csv_files(path: Path, workdir: Path) -> list[Path]:
    if zipfile.is_zipfile(path):
        out = []
        with zipfile.ZipFile(path) as zf:
            for member in zf.namelist():
                name = PurePosixPath(member).name
                if name.lower().endswith(".csv") and not name.startswith("."):
                    target = workdir / name
                    with zf.open(member) as src, open(target, "wb") as dst:
                        while chunk := src.read(1 << 20):
                            dst.write(chunk)
                    out.append(target)
        return out
    return [path] if path.suffix.lower() == ".csv" else []


def fetch(s3, bucket: str, session=requests, dry_run: bool = False) -> list[str]:
    """Returns the S3 keys of new or updated CSV files."""
    manifest = load_manifest(s3, bucket)
    uploaded: list[str] = []
    for res in list_resources(session):
        if manifest.get(res.key, {}).get("version") == res.version:
            continue
        log.info("new or updated: %s", res.url)
        if dry_run:
            uploaded.append(f"(dry run) {res.filename}")
            continue
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            raw = download(res.url, tmp / res.filename, session)
            keys = []
            for f in csv_files(raw, tmp):
                key = PREFIX + f.name
                s3.upload_file(str(f), bucket, key)
                keys.append(key)
        if not keys:
            log.warning("%s contained no CSV file", res.url)
        manifest[res.key] = {"url": res.url, "version": res.version, "files": keys}
        uploaded += keys
        # Saved after every file, so a crash halfway does not refetch everything.
        s3.put_object(Bucket=bucket, Key=MANIFEST,
                      Body=json.dumps(manifest, indent=2).encode())
    return uploaded


def main(argv: list[str] | None = None) -> None:
    import boto3

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    p.add_argument("--bucket", default=os.getenv("VELOCAST_DATA_BUCKET"))
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--trigger-retrain", action="store_true")
    args = p.parse_args(argv)
    if not args.bucket:
        raise SystemExit("Set VELOCAST_DATA_BUCKET or pass --bucket")

    new = fetch(boto3.client("s3"), args.bucket, dry_run=args.dry_run)
    print(json.dumps({"new_files": new}, indent=2))

    if new and args.trigger_retrain and not args.dry_run:
        from velocast.autopilot import _batch_api, job_from_cronjob

        name = job_from_cronjob(_batch_api(), os.getenv("POD_NAMESPACE", "velocast"),
                                os.getenv("VELOCAST_RETRAIN_CRONJOB", "velocast-retrain"),
                                "new-data", f"{len(new)} new BIXI file(s)")
        print(f"started retrain job {name}")


if __name__ == "__main__":
    main()
