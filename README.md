# AWS EBS Unused Volume Cleanup with AWS Lambda

Automatically identify unattached Amazon EBS volumes, create a backup snapshot, and delete the volume only after the snapshot has completed successfully.

## Project overview

This project uses an AWS Lambda function written in Python 3.12 to clean up old, unattached EBS volumes in an AWS Region.

The function:

1. Finds EBS volumes whose state is `available`.
2. Checks whether each volume is older than a configurable age threshold.
3. Skips volumes tagged `SkipAutoDelete=true`.
4. Creates an EBS snapshot for each eligible volume.
5. Waits until the snapshot reaches the `completed` state.
6. Checks that the volume is still unattached.
7. Deletes the volume only after the backup succeeds.
8. Writes execution details to Amazon CloudWatch Logs.

> **Safety first:** Run with `DRY_RUN=true` and review the logs before enabling deletion. Test actual deletion only with a disposable EBS volume.

## Architecture

```text
Amazon EventBridge Scheduler (optional)
                |
                v
        AWS Lambda (Python 3.12)
                |
                v
       Describe EBS Volumes
                |
                v
    Filter: state = available
                |
                v
   Check volume creation age and tags
                |
                v
       Create EBS Snapshot
                |
                v
   Wait for snapshot = completed
                |
                v
      Recheck volume is available
                |
                v
          Delete EBS Volume
                |
                v
       Amazon CloudWatch Logs
```

The Lambda function operates in the AWS Region where it is deployed. Deploy one function per Region if you need multi-Region cleanup.

## Repository structure

```text
aws-ebs-cleanup-lambda/
├── lambda_function.py
├── README.md
└── LICENSE
```

## Prerequisites

- An AWS account with permission to create Lambda functions and IAM roles.
- An EBS volume in the same Region as the Lambda function.
- Python 3.12 runtime.
- Basic knowledge of IAM, EC2/EBS, Lambda, and CloudWatch.

## Lambda configuration

| Setting | Value |
|---|---|
| Runtime | Python 3.12 |
| Handler | `lambda_function.lambda_handler` |
| Architecture | x86_64 (or arm64) |
| Memory | 256 MB (adjust if needed) |
| Timeout | Up to 900 seconds |
| Environment variable | `AGE_DAYS=30` |
| Environment variable | `DRY_RUN=true` |

The function uses the built-in `boto3` SDK available in the Lambda Python runtime. If you package your own dependencies, include a compatible `boto3` version.

### Environment variables

| Variable | Example | Description |
|---|---|---|
| `AGE_DAYS` | `30` | Only consider volumes created more than this many days ago. |
| `DRY_RUN` | `true` | When true, log eligible volumes without creating snapshots or deleting volumes. |

**Important:** `AGE_DAYS` is based on the volume's creation time. It does not measure how long the volume has been unattached.

## IAM execution role

Create an IAM role trusted by the Lambda service (`lambda.amazonaws.com`) and attach the following permissions.

Policy name: `EBS-Cleanup-Permissions`

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Effect": "Allow",
      "Action": [
        "ec2:DescribeVolumes",
        "ec2:DescribeSnapshots"
      ],
      "Resource": "*"
    },
    {
      "Effect": "Allow",
      "Action": [
        "ec2:CreateSnapshot",
        "ec2:CreateTags"
      ],
      "Resource": "*"
    },
    {
      "Effect": "Allow",
      "Action": [
        "ec2:DeleteVolume"
      ],
      "Resource": "*"
    }
  ]
}
```

Also attach the AWS managed policy:

- `AWSLambdaBasicExecutionRole` — allows the function to publish logs to CloudWatch Logs.

For production, follow least-privilege guidance and restrict permissions to the required resources and conditions where practical. Resource-level permissions for snapshot creation can require permissions on both the snapshot and source volume resources; validate any tightened policy before deployment.

## Lambda function

Save the following code as `lambda_function.py`.

```python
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
```

## How to deploy

1. Open the AWS Management Console and select the target Region.
2. Open **IAM → Roles → Create role**.
3. Select **AWS service → Lambda** as the trusted entity.
4. Attach `AWSLambdaBasicExecutionRole`.
5. Add the custom `EBS-Cleanup-Permissions` policy shown above.
6. Open **AWS Lambda → Create function → Author from scratch**.
7. Enter a function name, such as `ebs-unused-volume-cleanup`.
8. Select **Python 3.12** and the execution role created above.
9. Paste the code into `lambda_function.py` in the Lambda editor.
10. Set the timeout and environment variables.
11. Deploy the function.

## Testing

### Test 1: Dry run

Set:

```text
AGE_DAYS=30
DRY_RUN=true
```

Run a test invocation. Review the function's CloudWatch logs and confirm that only the expected unattached, old volumes are listed.

Example log:

```text
Looking for unused EBS volumes older than 30 days
Dry run mode: True
Eligible volume: vol-0123456789
DRY RUN: Would snapshot and delete vol-0123456789
```

No snapshots are created and no volumes are deleted in dry-run mode.

### Test 2: Actual execution

After reviewing the candidates, set:

```text
DRY_RUN=false
```

Test with a disposable EBS volume that contains no required data. Confirm that:

- A snapshot is created.
- The snapshot reaches `completed`.
- The source volume is deleted only after snapshot completion.
- The snapshot remains available in the account.

Example log:

```text
Eligible volume: vol-0123456789
Snapshot created: snap-0123456789
Snapshot completed: snap-0123456789
Successfully deleted volume: vol-0123456789
```

## Protecting important volumes

Add this tag to any volume that must never be automatically deleted by this function:

| Key | Value |
|---|---|
| `SkipAutoDelete` | `true` |

The function checks this tag and skips the volume.

## Optional: Schedule the cleanup

To run the function automatically:

1. Open **Amazon EventBridge → Scheduler**.
2. Create a schedule.
3. Choose a daily schedule, for example 2:00 AM.
4. Select the Lambda function as the target.
5. Configure the schedule's execution role and review the target input.
6. Start with `DRY_RUN=true` and inspect the logs before enabling destructive cleanup.

The schedule's time zone should be configured deliberately. For example, use `Asia/Kolkata` if the intended schedule is 2:00 AM IST.

## Operational considerations

- **Snapshot costs:** EBS snapshots incur storage charges. Define a retention policy and periodically review old snapshots.
- **Snapshot wait time:** Snapshot completion can take longer than expected. The waiter in this example allows up to 10 minutes. If it times out, the function logs a failure and does not delete the volume; the snapshot may still be in progress.
- **Lambda timeout:** A 15-minute timeout may be insufficient if many large volumes are processed. For larger environments, use a Step Functions workflow or process a limited number of volumes per invocation.
- **Volume state:** `available` means the volume is currently unattached. It does not prove that the volume is unwanted.
- **Age check:** This example uses creation age, not the date the volume became unattached.
- **Revalidation:** The function checks the volume state again before deletion, but a race is still possible between the check and the delete request. Use appropriate operational controls.
- **Encryption and access:** Ensure the Lambda role and relevant KMS key policies allow snapshot operations for encrypted volumes when customer-managed keys are involved.
- **Multi-Region:** EBS volumes and snapshots are regional resources. Deploy and monitor the function in every required Region.
- **Monitoring:** Configure CloudWatch alarms for Lambda errors, throttles, and duration. Consider notifications for failed cleanup attempts.
- **Deletion is destructive:** A snapshot is a recovery point, not a replacement for a tested restore process. Validate that snapshots can be restored before relying on them.

## Possible future improvements

- Use a tag such as `AutoDelete=true` as an explicit opt-in instead of considering every old unattached volume.
- Track when a volume first became unattached, rather than relying on its creation timestamp.
- Add snapshot retention and automated expiration.
- Send an Amazon SNS notification with a cleanup summary.
- Add a maximum number of volumes processed per invocation.
- Use AWS Step Functions for long-running or large-scale cleanup workflows.
- Add unit tests with mocked EC2 API calls.
- Deploy the infrastructure using Terraform or AWS SAM.

## Learning outcomes

By completing this project, you practise:

- AWS Lambda and Python automation.
- Boto3 and EC2 API integration.
- EBS snapshots and volume lifecycle management.
- IAM execution roles and permissions.
- Environment-based configuration.
- CloudWatch logging and troubleshooting.
- Safe automation of potentially destructive cloud operations.
