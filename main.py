from typing import Any, TypedDict
import subprocess
import json
import os
from datetime import datetime, timezone
from dotenv import load_dotenv
from pydantic import BaseModel
from fastapi import FastAPI, HTTPException
from fastapi import BackgroundTasks
import boto3
from botocore.config import Config


class ResticSnapshot(TypedDict):
    short_id: str
    id: str
    time: str
    paths: list[str]
    hostname: str
    username: str
    uid: int
    gid: int


class BackupHealth(BaseModel):
    healthy: bool
    last_backup: str
    hours_since_backup: float
    snapshot_id: str


class SnapshotInfo(BaseModel):
    id: str
    time: datetime
    paths: list[str]
    hostname: str


# json.laods() reutns dict[str, Any]
class DockerContainer(TypedDict):
    Names: str
    Status: str
    State: str
    Image: str
    Ports: str
    RunningFor: str


class ContainerInfo(BaseModel):
    name: str
    status: str
    state: str
    image: str
    ports: str
    running_for: str


class ContainerStatus(BaseModel):
    total: int
    containers: list[ContainerInfo]


load_dotenv()

app = FastAPI()


def run_backup_task():
    subprocess.run(["/home/jobibu/bin/restic.sh"], capture_output=True)


@app.post("/backups/run")
def trigger_backup(background_tasks: BackgroundTasks) -> dict[str, str]:
    background_tasks.add_task(run_backup_task)
    return {"status": "backup triggered"}


def get_snapshots() -> list[ResticSnapshot]:
    result = subprocess.run(
        ["restic", "snapshots", "--json"],
        env={
            "RESTIC_REPOSITORY": os.getenv("RESTIC_REPOSITORY"),
            "RESTIC_PASSWORD": os.getenv("RESTIC_PASSWORD"),
            "AWS_ACCESS_KEY_ID": os.getenv("AWS_ACCESS_KEY_ID"),
            "AWS_SECRET_ACCESS_KEY": os.getenv("AWS_SECRET_ACCESS_KEY"),
            "HOME": os.environ["HOME"],
        },
        capture_output=True,
        text=True,
    )
    return json.loads(result.stdout)


@app.get("/backups/snapshots")
def list_snapshots() -> dict[str, Any]:
    snapshots = get_snapshots()
    return {"total": len(snapshots), "snapshots": snapshots}


@app.get("/backups/latest")
def latest_snapshot() -> SnapshotInfo:
    snapshots = get_snapshots()
    latest = snapshots[-1]
    return SnapshotInfo(
        id=latest["short_id"],
        time=datetime.fromisoformat(latest["time"].replace("Z", "+00:00")),
        paths=list(latest["paths"]),
        hostname=latest["hostname"],
    )


@app.get("/backups/health")
def backup_health() -> BackupHealth:
    snapshots = get_snapshots()
    latest = snapshots[-1]

    # parse snapshot time
    snapshot_time = datetime.fromisoformat(latest["time"].replace("Z", "+00:00"))
    now = datetime.now(timezone.utc)
    hours_since = (now - snapshot_time).total_seconds() / 3600

    healthy = hours_since < 25  # 1hr buffer past 24hr schedule

    return BackupHealth(
        healthy=healthy,
        last_backup=latest["time"],
        hours_since_backup=round(hours_since, 1),
        snapshot_id=latest["short_id"],
    )


@app.get("/containers/status")
def container_status() -> ContainerStatus:
    result = subprocess.run(
        ["docker", "ps", "--format", "{{json .}}"], capture_output=True, text=True
    )

    containers: list[DockerContainer] = [
        json.loads(line) for line in result.stdout.strip().split("\n") if line
    ]

    # return only useful fields
    # Labels field is cramped with docker compose metadata that is too noisy
    clean = [
        ContainerInfo(
            name=c["Names"],
            status=c["Status"],
            state=c["State"],
            image=c["Image"],
            ports=c["Ports"],
            running_for=c["RunningFor"],
        )
        for c in containers
    ]

    # return {"total": len(containers), "containers": containers}
    return ContainerStatus(total=len(clean), containers=clean)


@app.post("/containers/restart/{container_name}")
def container_restart(container_name: str) -> dict[str, str]:
    result = subprocess.run(
        ["docker", "restart", container_name], capture_output=True, text=True
    )
    if result.returncode != 0:
        raise HTTPException(status_code=500, detail=result.stderr)
    return {"status": "restarted", "container": container_name}


@app.get("/metrics/last-export")
def last_export() -> dict[str, Any]:
    result = subprocess.run(
        ["/usr/local/bin/aws", "s3", "ls", "s3://analytics/prometheus/", "--recursive"],
        capture_output=True,
        text=True,
        env={
            "AWS_ACCESS_KEY_ID": os.getenv("AWS_ACCESS_KEY_ID"),
            "AWS_SECRET_ACCESS_KEY": os.getenv("AWS_SECRET_ACCESS_KEY"),
            "AWS_DEFAULT_REGION": "garage",
            "AWS_ENDPOINT_URL": "http://localhost:3900",
            "HOME": os.environ["HOME"],
        },
    )
    files = result.stdout.strip().split("\n")
    latest = files[-1] if files else None
    if latest:
        parts = latest.split()
        return {
            "last_export_date": parts[0],
            "last_export_time": parts[1],
            "last_export_file": parts[3],
            "total_files": len(files),
        }
    return {"error": "no exports found"}


# to access garage
def get_s3_client():
    return boto3.client(
        "s3",
        endpoint_url="http://localhost:3900",
        aws_access_key_id=os.getenv("AWS_ACCESS_KEY_ID"),
        aws_secret_access_key=os.getenv("AWS_SECRET_ACCESS_KEY"),
        region_name="garage",
        config=Config(signature_version="s3v4"),
    )


@app.get("/storage/buckets")
def list_buckets() -> dict[str, Any]:
    s3 = get_s3_client()
    response = s3.list_buckets()
    return {"buckets": [b["Name"] for b in response["Buckets"]]}


@app.get("/storage/{bucket}/objects")
def list_objects(bucket: str) -> dict[str, Any]:
    s3 = get_s3_client()
    response = s3.list_objects_v2(Bucket=bucket)
    objects = [
        {"key": o["Key"], "size": o["Size"], "last_modified": str(o["LastModified"])}
        for o in response.get("Contents", [])
    ]

    return {"bucket": bucket, "total": len(objects), "objects": objects}
