import io
import json
import zipfile

import pytest

moto = pytest.importorskip("moto")

BUCKET = "velocast-fetch-test"
REGION = "ca-central-1"


class FakeResponse:
    def __init__(self, payload=None, content=b""):
        self._payload, self._content = payload, content

    def raise_for_status(self):
        pass

    def json(self):
        return self._payload

    def iter_content(self, chunk_size=1):
        yield self._content

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def zipped(files: dict[str, str]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, text in files.items():
            zf.writestr(name, text)
    return buf.getvalue()


class FakeSession:
    """CKAN package_show plus the files it points to."""

    def __init__(self, resources, files):
        self.resources, self.files, self.downloads = resources, files, []

    def get(self, url, params=None, stream=False, timeout=None):
        if url.endswith("/package_show"):
            return FakeResponse({"result": {"resources": self.resources}})
        self.downloads.append(url)
        return FakeResponse(content=self.files[url])


@pytest.fixture
def s3(monkeypatch):
    import boto3

    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("AWS_DEFAULT_REGION", REGION)
    monkeypatch.delenv("VELOCAST_BIXI_URLS", raising=False)
    with moto.mock_aws():
        client = boto3.client("s3", region_name=REGION)
        client.create_bucket(Bucket=BUCKET,
                             CreateBucketConfiguration={"LocationConstraint": REGION})
        yield client


def resources(version="2026-11-01"):
    return [
        {"id": "r1", "name": "Trips 2025", "format": "ZIP",
         "url": "https://example.org/DonneesOuvertes2025.zip", "last_modified": version},
        {"id": "r2", "name": "Stations", "format": "CSV",
         "url": "https://example.org/stations.csv", "last_modified": "2026-01-01"},
        {"id": "r3", "name": "Website", "format": "HTML", "url": "https://bixi.com/open-data"},
    ]


FILES = {
    "https://example.org/DonneesOuvertes2025.zip": zipped({
        "2025/DonneesOuvertes2025_0102.csv": "STARTSTATIONNAME,STARTTIMEMS\nA,1\n",
        "2025/readme.txt": "ignore me",
        "__MACOSX/._junk.csv": "x",
    }),
    "https://example.org/stations.csv": b"name,lat\nA,45.5\n",
}


def test_first_run_uploads_csvs_and_skips_html(s3):
    from velocast.fetch import fetch

    session = FakeSession(resources(), FILES)
    new = fetch(s3, BUCKET, session=session)
    assert sorted(new) == ["raw/bixi/DonneesOuvertes2025_0102.csv", "raw/bixi/stations.csv"]
    assert "https://bixi.com/open-data" not in session.downloads
    body = s3.get_object(Bucket=BUCKET, Key="raw/bixi/_manifest.json")["Body"].read()
    manifest = json.loads(body)
    assert set(manifest) == {"r1", "r2"}


def test_second_run_downloads_nothing(s3):
    from velocast.fetch import fetch

    fetch(s3, BUCKET, session=FakeSession(resources(), FILES))
    session = FakeSession(resources(), FILES)
    assert fetch(s3, BUCKET, session=session) == []
    assert session.downloads == []


def test_updated_resource_is_fetched_again(s3):
    from velocast.fetch import fetch

    fetch(s3, BUCKET, session=FakeSession(resources(), FILES))
    session = FakeSession(resources(version="2026-12-01"), FILES)
    assert fetch(s3, BUCKET, session=session) == ["raw/bixi/DonneesOuvertes2025_0102.csv"]


def test_dry_run_writes_nothing(s3):
    from velocast.fetch import fetch

    new = fetch(s3, BUCKET, session=FakeSession(resources(), FILES), dry_run=True)
    assert len(new) == 2
    assert "Contents" not in s3.list_objects_v2(Bucket=BUCKET)


def test_explicit_urls_override_ckan(s3, monkeypatch):
    from velocast.fetch import fetch

    monkeypatch.setenv("VELOCAST_BIXI_URLS", "https://example.org/stations.csv")
    session = FakeSession([], FILES)
    assert fetch(s3, BUCKET, session=session) == ["raw/bixi/stations.csv"]
