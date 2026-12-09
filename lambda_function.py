import boto3
import os
import logging
from datetime import datetime, timezone, timedelta

logger = logging.getLogger()
logger.setLevel(logging.INFO)

ec2 = boto3.client("ec2")

AGE_DAYS = int(os.environ.get("AGE_DAYS", "30"))
DRY_RUN = os.environ.get("DRY_RUN", "true").lower() == "true"


def lambda_handler(event, context):
    cutoff_date = datetime.now(timezone.utc) - timedelta(days=AGE_DAYS)

    logger.info(
        "Looking for unused EBS volumes older than %s days",
        AGE_DAYS
    )
    logger.info("Dry run mode: %s", DRY_RUN)

    paginator = ec2.get_paginator("describe_volumes")

    deleted_count = 0
    snapshot_count = 0
    skipped_count = 0
    failed_count = 0

    for page in paginator.paginate(
        Filters=[
            {
                "Name": "status",
                "Values": ["available"]
            }
        ]
    ):
        for volume in page["Volumes"]:
            volume_id = volume["VolumeId"]
            create_time = volume["CreateTime"]

            # Only consider volumes older than the configured threshold.
            if create_time > cutoff_date:
                continue

            # Skip volumes protected by a tag.
            tags = {
                tag["Key"]: tag["Value"]
                for tag in volume.get("Tags", [])
            }

            if tags.get("SkipAutoDelete", "").lower() == "true":
                logger.info("Skipping protected volume: %s", volume_id)
                skipped_count += 1
                continue

            logger.info(
                "Eligible volume: %s, created: %s",
                volume_id,
                create_time
            )

            if DRY_RUN:
                logger.info(
                    "DRY RUN: Would snapshot and delete %s",
                    volume_id
                )
                continue

            try:
                # Create a backup snapshot before deleting the volume.
                snapshot = ec2.create_snapshot(
                    VolumeId=volume_id,
                    Description=(
                        "Backup before deleting unused volume "
                        f"{volume_id}"
                    ),
                    TagSpecifications=[
                        {
                            "ResourceType": "snapshot",
                            "Tags": [
                                {
                                    "Key": "Purpose",
                                    "Value": "PreDeletionBackup"
                                },
                                {
                                    "Key": "SourceVolume",
                                    "Value": volume_id
                                }
                            ]
                        }
                    ]
                )

                snapshot_id = snapshot["SnapshotId"]
                logger.info("Snapshot created: %s", snapshot_id)

                # Do not delete the source volume unless the snapshot completes.
                waiter = ec2.get_waiter("snapshot_completed")
                waiter.wait(
                    SnapshotIds=[snapshot_id],
                    WaiterConfig={
                        "Delay": 15,
                        "MaxAttempts": 40
                    }
                )

                snapshot_count += 1
                logger.info("Snapshot completed: %s", snapshot_id)

                # Recheck the volume state immediately before deletion.
                current_volume = ec2.describe_volumes(
                    VolumeIds=[volume_id]
                )["Volumes"][0]

                if current_volume["State"] != "available":
                    logger.warning(
                        "Volume %s is no longer available; skipping deletion",
                        volume_id
                    )
                    skipped_count += 1
                    continue

                ec2.delete_volume(VolumeId=volume_id)
                deleted_count += 1

                logger.info(
                    "Successfully deleted volume: %s",
                    volume_id
                )

            except Exception:
                failed_count += 1
                logger.exception(
                    "Failed processing volume: %s",
                    volume_id
                )

    return {
        "statusCode": 200,
        "body": {
            "age_days": AGE_DAYS,
            "dry_run": DRY_RUN,
            "snapshots_completed": snapshot_count,
            "volumes_deleted": deleted_count,
            "volumes_skipped": skipped_count,
            "volumes_failed": failed_count
        }
    }
